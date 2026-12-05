"""Per-process internet traffic from live `netstat` socket counters.

A process is treated as using the internet when it owns a TCP or UDP socket
whose remote end is a concrete address outside every directly connected subnet.
LAN, loopback, link-local and multicast traffic stay out of the list. A UDP
socket with no peer (`*.*`) has no address to classify, so it is included only
once it has transferred bytes and its local end is not loopback or link-local;
that is the best evidence available, and it can still be local multicast.

Byte totals are the cumulative counters of the sockets open at sample time, so
they reset when a connection closes. Rates come from two netstat snapshots.
Sockets with no owning PID (or PID 0) are grouped into one "unattributed" row.
"""

from __future__ import annotations

import ipaddress
import time
from typing import Any

import psutil

from cuisle.model import InternetProcess
from cuisle.runner import Runner
from cuisle.samplers.connections import parse_netstat

_CLOSED_STATES = {"CLOSED", "LISTEN"}
_PROTOCOLS = ("tcp", "udp")


def _interface_network(
    address: str, netmask: str | None
) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    """Turn one psutil address entry into a network, or None if unusable."""
    host = address.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not netmask:
        return None
    try:
        if ip.version == 4:
            return ipaddress.ip_network(f"{ip}/{netmask}", strict=False)
        # psutil reports IPv6 netmasks as an address (`ffff:ffff:...::`),
        # which ipaddress rejects; convert a contiguous mask to a prefix.
        mask = int(ipaddress.IPv6Address(netmask))
        prefix = mask.bit_count()
        if mask != ((1 << prefix) - 1) << (128 - prefix):
            return None
        return ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
    except ValueError:
        return None


def local_networks(psutil_module: Any = psutil) -> list[Any]:
    """Return the directly connected IPv4 and IPv6 networks of this host."""
    networks: list[Any] = []
    try:
        interfaces = psutil_module.net_if_addrs()
    except Exception:  # noqa: BLE001 - interface lookup is best effort
        return networks
    for addresses in interfaces.values():
        for entry in addresses:
            network = _interface_network(
                str(getattr(entry, "address", "")),
                getattr(entry, "netmask", None),
            )
            if network is not None and network not in networks:
                networks.append(network)
    return networks


def is_internet_address(address: str, networks: list[Any]) -> bool:
    """True when an address is a concrete remote end outside every local subnet."""
    host = (address or "").split("%", 1)[0].strip()
    if not host or host == "*":
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    return not any(
        network.version == ip.version and ip in network for network in networks
    )


def _parse_address(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    host = (address or "").split("%", 1)[0].strip()
    if not host or host == "*":
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _local_endpoint(address: str) -> bool:
    """True for a loopback or link-local local end (never an internet socket)."""
    ip = _parse_address(address)
    return bool(ip and (ip.is_loopback or ip.is_link_local))


def _is_peerless_udp(row: dict[str, Any]) -> bool:
    """A UDP socket with no peer counts once it has moved bytes."""
    if not row["proto"].startswith("udp"):
        return False
    if row["remote_addr"] not in ("", "*"):
        return False
    if row["rx_bytes"] <= 0 and row["tx_bytes"] <= 0:
        return False
    return not _local_endpoint(row["local_addr"])


def is_internet_row(row: dict[str, Any], networks: list[Any]) -> bool:
    """True for a live socket whose peer is off-link (or a peerless UDP flow)."""
    return row["state"] not in _CLOSED_STATES and (
        is_internet_address(row["remote_addr"], networks) or _is_peerless_udp(row)
    )


def socket_key(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row["proto"],
        row["local_addr"],
        row["local_port"],
        row["remote_addr"],
        row["remote_port"],
        row["pid"],
    )


def process_info(
    pid: int, psutil_module: Any
) -> tuple[str | None, str | None, int | None, str | None]:
    try:
        process = psutil_module.Process(pid)
        return (
            process.name(),
            process.username(),
            int(process.create_time() * 1000),
            process.status(),
        )
    except Exception:  # noqa: BLE001 - a vanished or denied process is not fatal
        return (None, None, None, None)


def aggregate(
    first: list[dict[str, Any]],
    second: list[dict[str, Any]],
    networks: list[Any],
    duration_s: float,
    psutil_module: Any = psutil,
) -> list[InternetProcess]:
    """Aggregate two netstat snapshots into per-process internet traffic."""
    elapsed = max(0.001, duration_s)
    previous = {
        socket_key(row): row for row in first if is_internet_row(row, networks)
    }
    current = {
        socket_key(row): row for row in second if is_internet_row(row, networks)
    }
    totals: dict[int | None, dict[str, Any]] = {}
    for key, row in current.items():
        pid = row["pid"]
        if pid in (None, 0):
            pid = None
        entry = totals.setdefault(
            pid,
            {
                "connection_count": 0,
                "recv_bytes": 0,
                "sent_bytes": 0,
                "rx_bps": 0.0,
                "tx_bps": 0.0,
            },
        )
        entry["connection_count"] += 1
        entry["recv_bytes"] += int(row["rx_bytes"])
        entry["sent_bytes"] += int(row["tx_bytes"])
        before = previous.get(key)
        if before is not None:
            entry["rx_bps"] += max(0, row["rx_bytes"] - before["rx_bytes"]) / elapsed
            entry["tx_bps"] += max(0, row["tx_bytes"] - before["tx_bytes"]) / elapsed
    rows: list[InternetProcess] = []
    for pid, entry in totals.items():
        if pid is None:
            name, username, started_ms, status = "unattributed", None, None, None
        else:
            name, username, started_ms, status = process_info(pid, psutil_module)
        rows.append(
            InternetProcess(
                pid=pid,
                name=name,
                username=username,
                started_ms=started_ms,
                status=status,
                **entry,
            )
        )
    return rows


def snapshot_sockets(runner: Runner) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for proto in _PROTOCOLS:
        result = runner.run(["netstat", "-anv", "-p", proto], timeout=10)
        if result.ok:
            rows.extend(parse_netstat(result.stdout))
        else:
            errors.append((result.stderr or f"netstat -p {proto} failed").strip())
    if errors:
        raise RuntimeError("; ".join(errors))
    return rows


def sample_internet(
    runner: Runner, interval_s: float, psutil_module: Any = psutil
) -> tuple[list[InternetProcess], float]:
    """Sample netstat twice and return per-process internet traffic and the gap."""
    networks = local_networks(psutil_module)
    first = snapshot_sockets(runner)
    started = time.monotonic()
    time.sleep(max(0.0, interval_s))
    second = snapshot_sockets(runner)
    elapsed = max(0.001, time.monotonic() - started)
    return aggregate(first, second, networks, elapsed, psutil_module), elapsed
