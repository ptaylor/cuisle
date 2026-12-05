"""Live bipartite graph of process-to-internet connections.

The graph is built from the same two `netstat` snapshots as `cuisle internet`:
each process is a source node, each distinct remote IP address is a target node,
and an edge aggregates every socket between that process and that IP. A remote
IP keeps its node while any process still talks to it; a target shared by two
processes has two edges. When an edge disappears it is kept, greyed, for
`retention_s` so a dropped connection does not vanish instantly.

Byte totals are the cumulative counters of the sockets open at sample time, so
they fall when a socket closes; the last value is retained while the edge is
greyed. Rates are the delta between the two snapshots of one refresh.

The map command enables reverse DNS by default (`--no-dns` disables it). Names
are resolved on a background thread with a TTL cache so a slow or dead PTR
lookup never stalls sampling; a missing name is cached for less time than a
present one.
"""

from __future__ import annotations

import ipaddress
import logging
import queue
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import psutil

from cuisle.runner import Runner
from cuisle.samplers.internet import (
    is_internet_row,
    local_networks,
    process_info,
    snapshot_sockets,
    socket_key,
)

LOG = logging.getLogger("cuisle.map")

UNATTRIBUTED = "unattributed"


def _process_key(pid: int | None) -> str:
    return f"pid:{pid}" if pid is not None else UNATTRIBUTED


def _target_ip(address: str) -> str | None:
    """Normalise a netstat remote address to the IP string used as node key."""
    host = (address or "").split("%", 1)[0].strip()
    if not host or host == "*":
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


def _protocol(name: str) -> str:
    """Collapse netstat's `tcp4`/`tcp6`/`udp4` names to their family label."""
    return "udp" if name.startswith("udp") else "tcp"


def _system_reverse_lookup(ip: str) -> str | None:
    return socket.gethostbyaddr(ip)[0]


class DnsCache:
    """Reverse-DNS names, resolved off the sampling thread and cached by TTL."""

    def __init__(
        self,
        enabled: bool = True,
        resolver: Callable[[str], str | None] | None = None,
        positive_ttl_s: float = 3600.0,
        negative_ttl_s: float = 300.0,
        sync: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.enabled = enabled
        self._resolver = resolver or _system_reverse_lookup
        self._positive_ttl = positive_ttl_s
        self._negative_ttl = negative_ttl_s
        self._sync = sync or not enabled
        self._clock = clock
        self._lock = threading.Lock()
        self._names: dict[str, tuple[str | None, float]] = {}
        self._pending: set[str] = set()
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        if enabled and not self._sync:
            self._thread = threading.Thread(
                target=self._run, name="cuisle-dns", daemon=True
            )
            self._thread.start()

    def lookup(self, ip: str) -> str | None:
        """Return a cached name, or None while a lookup is queued."""
        if not self.enabled or not ip:
            return None
        key = ip.split("%", 1)[0]
        now = self._clock()
        if self._sync:
            with self._lock:
                cached = self._names.get(key)
                if cached is not None and cached[1] > now:
                    return cached[0]
            name = self._resolve(key)
            self._store(key, name)
            return name
        with self._lock:
            cached = self._names.get(key)
            if cached is not None and cached[1] > now:
                return cached[0]
            stale = cached[0] if cached is not None else None
            if key not in self._pending:
                self._pending.add(key)
                self._queue.put(key)
        return stale

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._queue.put(None)
        thread.join(timeout=2.0)
        self._thread = None

    def _store(self, key: str, name: str | None) -> None:
        ttl = self._positive_ttl if name else self._negative_ttl
        with self._lock:
            self._names[key] = (name, self._clock() + ttl)

    def _resolve(self, ip: str) -> str | None:
        try:
            name = self._resolver(ip)
        except (OSError, UnicodeError):
            return None
        if not name:
            return None
        name = str(name).rstrip(".")
        return None if name == ip else name

    def _run(self) -> None:
        while True:
            ip = self._queue.get()
            if ip is None:
                return
            name = self._resolve(ip)
            self._store(ip, name)
            with self._lock:
                self._pending.discard(ip)


@dataclass(slots=True)
class MapProcess:
    key: str
    pid: int | None
    name: str | None
    username: str | None
    started_ms: int | None
    status: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "pid": self.pid,
            "name": self.name,
            "username": self.username,
            "started_ms": self.started_ms,
            "status": self.status,
        }


@dataclass(slots=True)
class MapEdge:
    key: str
    source: str
    target: str
    connection_count: int = 0
    recv_bytes: int = 0
    sent_bytes: int = 0
    rx_bps: float = 0.0
    tx_bps: float = 0.0
    protocols: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()
    active: bool = True
    last_seen_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "source": self.source,
            "target": self.target,
            "connection_count": self.connection_count,
            "recv_bytes": self.recv_bytes,
            "sent_bytes": self.sent_bytes,
            "rx_bps": self.rx_bps,
            "tx_bps": self.tx_bps,
            "total_bps": self.rx_bps + self.tx_bps,
            "protocols": list(self.protocols),
            "ports": list(self.ports),
            "active": self.active,
            "last_seen_ms": self.last_seen_ms,
        }


class MapGraph:
    """Thread-safe store of live edges, with a grey retention window."""

    def __init__(
        self,
        retention_s: float = 30.0,
        psutil_module: Any = psutil,
        dns: DnsCache | None = None,
    ) -> None:
        self.retention_ms = max(0, int(retention_s * 1000))
        self.psutil = psutil_module
        self.dns = dns
        self._lock = threading.Lock()
        self._edges: dict[str, MapEdge] = {}
        self._processes: dict[str, MapProcess] = {}
        self._last_update_ms: int | None = None
        self._last_interval_s = 0.0

    def update(
        self,
        first: list[dict[str, Any]],
        second: list[dict[str, Any]],
        networks: list[Any],
        duration_s: float,
        now_ms: int,
    ) -> None:
        """Merge one refresh's two netstat snapshots into the graph."""
        elapsed = max(0.001, duration_s)
        previous = {
            socket_key(row): row for row in first if is_internet_row(row, networks)
        }
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        processes: dict[str, MapProcess] = {}

        for row in second:
            if not is_internet_row(row, networks):
                continue
            pid = row["pid"]
            if pid in (None, 0):
                pid = None
            target = _target_ip(row["remote_addr"])
            if target is None:
                continue
            source = _process_key(pid)
            group = grouped.get((source, target))
            if group is None:
                group = {
                    "connection_count": 0,
                    "recv_bytes": 0,
                    "sent_bytes": 0,
                    "rx_bps": 0.0,
                    "tx_bps": 0.0,
                    "protocols": set(),
                    "ports": set(),
                }
                grouped[(source, target)] = group
                processes[source] = self._process_meta(source, pid)
            group["connection_count"] += 1
            group["recv_bytes"] += int(row["rx_bytes"])
            group["sent_bytes"] += int(row["tx_bytes"])
            before = previous.get(socket_key(row))
            if before is not None:
                group["rx_bps"] += max(0, row["rx_bytes"] - before["rx_bytes"]) / elapsed
                group["tx_bps"] += max(0, row["tx_bytes"] - before["tx_bytes"]) / elapsed
            group["protocols"].add(_protocol(row["proto"]))
            if row["remote_port"] is not None:
                group["ports"].add(int(row["remote_port"]))

        with self._lock:
            for edge in self._edges.values():
                edge.active = False
                edge.rx_bps = 0.0
                edge.tx_bps = 0.0
            for (source, target), group in grouped.items():
                key = f"{source}|{target}"
                edge = self._edges.get(key)
                if edge is None:
                    edge = MapEdge(key=key, source=source, target=target)
                    self._edges[key] = edge
                edge.connection_count = group["connection_count"]
                edge.recv_bytes = group["recv_bytes"]
                edge.sent_bytes = group["sent_bytes"]
                edge.rx_bps = group["rx_bps"]
                edge.tx_bps = group["tx_bps"]
                edge.protocols = tuple(sorted(group["protocols"]))
                edge.ports = tuple(sorted(group["ports"]))
                edge.active = True
                edge.last_seen_ms = now_ms
            self._processes.update(processes)
            self._last_update_ms = now_ms
            self._last_interval_s = elapsed

    def _process_meta(self, key: str, pid: int | None) -> MapProcess:
        if pid is None:
            return MapProcess(key, None, UNATTRIBUTED, None, None, None)
        name, username, started_ms, status = process_info(pid, self.psutil)
        return MapProcess(key, pid, name, username, started_ms, status)

    def snapshot(self, now_ms: int) -> dict[str, Any]:
        """Return nodes and edges, pruning anything greyed beyond retention."""
        cutoff = now_ms - self.retention_ms
        with self._lock:
            for key in [
                key
                for key, edge in self._edges.items()
                if not edge.active and edge.last_seen_ms < cutoff
            ]:
                del self._edges[key]
            live_sources = {edge.source for edge in self._edges.values()}
            self._processes = {
                key: value
                for key, value in self._processes.items()
                if key in live_sources
            }
            edges = [edge.as_dict() for edge in self._edges.values()]
            processes = dict(self._processes)
            last_update_ms = self._last_update_ms
            last_interval_s = self._last_interval_s

        process_nodes: dict[str, dict[str, Any]] = {}
        target_nodes: dict[str, dict[str, Any]] = {}
        totals = {
            "rx_bps": 0.0,
            "tx_bps": 0.0,
            "recv_bytes": 0,
            "sent_bytes": 0,
            "connections": 0,
        }

        for edge in edges:
            for store, key, label in (
                (process_nodes, edge["source"], "process"),
                (target_nodes, edge["target"], "target"),
            ):
                node = store.get(key)
                if node is None:
                    node = {
                        "key": key,
                        "kind": label,
                        "connection_count": 0,
                        "recv_bytes": 0,
                        "sent_bytes": 0,
                        "rx_bps": 0.0,
                        "tx_bps": 0.0,
                        "active": False,
                        "last_seen_ms": 0,
                    }
                    store[key] = node
                node["recv_bytes"] += edge["recv_bytes"]
                node["sent_bytes"] += edge["sent_bytes"]
                node["rx_bps"] += edge["rx_bps"]
                node["tx_bps"] += edge["tx_bps"]
                node["active"] = node["active"] or edge["active"]
                node["last_seen_ms"] = max(node["last_seen_ms"], edge["last_seen_ms"])
                if edge["active"]:
                    node["connection_count"] += edge["connection_count"]
            if edge["active"]:
                totals["rx_bps"] += edge["rx_bps"]
                totals["tx_bps"] += edge["tx_bps"]
                totals["recv_bytes"] += edge["recv_bytes"]
                totals["sent_bytes"] += edge["sent_bytes"]
                totals["connections"] += edge["connection_count"]

        process_rows: list[dict[str, Any]] = []
        for key, node in process_nodes.items():
            meta = processes.get(key)
            row = dict(node)
            row["total_bps"] = node["rx_bps"] + node["tx_bps"]
            if meta is None:
                row.update(
                    {"pid": None, "name": UNATTRIBUTED, "username": None,
                     "started_ms": None, "status": None}
                )
            else:
                row.update(meta.as_dict())
                row["kind"] = "process"
                row["key"] = key
            process_rows.append(row)

        target_rows: list[dict[str, Any]] = []
        for key, node in target_nodes.items():
            row = dict(node)
            row["ip"] = key
            row["dns_name"] = self.dns.lookup(key) if self.dns else None
            row["total_bps"] = node["rx_bps"] + node["tx_bps"]
            target_rows.append(row)

        process_rows.sort(key=lambda row: (str(row.get("name") or ""), row.get("pid") or 0))
        target_rows.sort(key=lambda row: (str(row.get("dns_name") or ""), row["ip"]))
        edges.sort(
            key=lambda edge: (
                not edge["active"],
                -edge["total_bps"],
                edge["source"],
                edge["target"],
            )
        )
        return {
            "sampled_at_ms": last_update_ms,
            "interval_s": round(last_interval_s, 3),
            "retention_s": self.retention_ms / 1000,
            "dns_enabled": bool(self.dns and self.dns.enabled),
            "processes": process_rows,
            "targets": target_rows,
            "edges": edges,
            "totals": totals,
        }


class MapMonitor:
    """Own the sampler thread, the DNS cache and the graph."""

    def __init__(
        self,
        runner: Runner | None = None,
        psutil_module: Any = psutil,
        interval_s: float = 2.0,
        retention_s: float = 30.0,
        dns: DnsCache | None = None,
    ) -> None:
        self.runner = runner or Runner()
        self.psutil = psutil_module
        self.interval_s = max(0.25, float(interval_s))
        self.dns = dns
        self.graph = MapGraph(
            retention_s=retention_s, psutil_module=psutil_module, dns=dns
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._error: str | None = None
        self._last_sample_monotonic: float | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="cuisle-map", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_s + 12.0)
            self._thread = None
        if self.dns is not None:
            self.dns.stop()

    def sample_once(self, wait: Callable[[float], Any] | None = None) -> None:
        """Take two snapshots, merge them, and record any failure."""
        wait = wait or time.sleep
        networks = local_networks(self.psutil)
        first = snapshot_sockets(self.runner)
        started = time.monotonic()
        wait(self.interval_s)
        second = snapshot_sockets(self.runner)
        elapsed = max(0.001, time.monotonic() - started)
        now_ms = int(time.time() * 1000)
        self.graph.update(first, second, networks, elapsed, now_ms)
        with self._lock:
            self._error = None
            self._last_sample_monotonic = time.monotonic()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.sample_once(wait=self._stop.wait)
            except Exception as exc:  # noqa: BLE001 - one bad sample must not kill the thread
                with self._lock:
                    self._error = str(exc)
                LOG.warning("map sample failed: %s", exc)
                self._stop.wait(min(5.0, self.interval_s))

    def snapshot(self) -> dict[str, Any]:
        payload = self.graph.snapshot(int(time.time() * 1000))
        with self._lock:
            error = self._error
            last = self._last_sample_monotonic
        payload["error"] = error
        payload["stale"] = (
            last is None or (time.monotonic() - last) > max(10.0, self.interval_s * 3)
        )
        return payload
