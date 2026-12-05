from __future__ import annotations

import socket
import threading
import time

from conftest import FakeProcess, FakePsutil, addr

from cuisle.samplers.internet import local_networks
from cuisle.samplers.map import DnsCache, MapGraph


def _row(
    pid: int | None = 100,
    remote: str = "203.0.113.10",
    remote_port: int | None = 443,
    local: str = "192.168.100.20",
    local_port: int = 50000,
    rx: int = 0,
    tx: int = 0,
    proto: str = "tcp4",
    state: str = "ESTABLISHED",
) -> dict:
    return {
        "proto": proto,
        "local_addr": local,
        "local_port": local_port,
        "remote_addr": remote,
        "remote_port": remote_port,
        "state": state,
        "rx_bytes": rx,
        "tx_bytes": tx,
        "pid": pid,
    }


def _setup() -> tuple[FakePsutil, list, MapGraph]:
    ps = FakePsutil(
        addrs={
            "en0": [
                addr(socket.AF_INET, "192.168.100.20", "255.255.255.0"),
                addr(socket.AF_INET6, "2001:db8:1::5", "ffff:ffff:ffff:ffff::"),
            ],
            "lo0": [addr(socket.AF_INET, "127.0.0.1", "255.0.0.0")],
        },
        processes=[
            FakeProcess(100, "browser", user="paul"),
            FakeProcess(200, "sync", user="paul"),
        ],
    )
    networks = local_networks(ps)
    graph = MapGraph(retention_s=30, psutil_module=ps)
    return ps, networks, graph


def test_map_shares_target_nodes_and_aggregates_ports() -> None:
    _, networks, graph = _setup()
    first = [
        _row(pid=100, remote_port=443, rx=1000, tx=500),
        _row(pid=100, remote_port=80, local_port=50001, rx=200, tx=100),
        _row(pid=200, local_port=60000, rx=300, tx=200),
        _row(pid=100, remote="192.168.100.30", local_port=50003, rx=9999, tx=9999),
        _row(pid=100, remote="127.0.0.1", local_port=50004, rx=9999, tx=9999),
    ]
    second = [
        _row(pid=100, remote_port=443, rx=1200, tx=600),
        _row(pid=100, remote_port=80, local_port=50001, rx=400, tx=200),
        _row(pid=200, local_port=60000, rx=500, tx=300),
        _row(pid=100, remote="192.168.100.30", local_port=50003, rx=10000, tx=10000),
        _row(pid=100, remote="127.0.0.1", local_port=50004, rx=10000, tx=10000),
    ]
    graph.update(first, second, networks, 2.0, now_ms=1_000_000)
    payload = graph.snapshot(now_ms=1_000_000)

    assert len(payload["targets"]) == 1
    assert len(payload["processes"]) == 2

    edges = {edge["key"]: edge for edge in payload["edges"]}
    browser_shared = edges["pid:100|203.0.113.10"]
    assert browser_shared["connection_count"] == 2
    assert browser_shared["recv_bytes"] == 1600
    assert browser_shared["sent_bytes"] == 800
    assert browser_shared["rx_bps"] == 200.0
    assert browser_shared["tx_bps"] == 100.0
    assert browser_shared["protocols"] == ["tcp"]
    assert browser_shared["ports"] == [80, 443]
    assert browser_shared["active"] is True

    sync_shared = edges["pid:200|203.0.113.10"]
    assert sync_shared["connection_count"] == 1
    assert sync_shared["rx_bps"] == 100.0
    assert sync_shared["tx_bps"] == 50.0

    shared_target = next(
        target for target in payload["targets"] if target["ip"] == "203.0.113.10"
    )
    assert shared_target["active"] is True
    assert shared_target["connection_count"] == 3
    assert shared_target["recv_bytes"] == 2100
    assert shared_target["rx_bps"] == 300.0
    assert shared_target["tx_bps"] == 150.0
    assert shared_target["dns_name"] is None

    browser = next(node for node in payload["processes"] if node["pid"] == 100)
    assert browser["active"] is True
    assert browser["name"] == "browser"
    assert browser["username"] == "paul"
    assert browser["connection_count"] == 2
    assert browser["total_bps"] == 300.0

    assert payload["totals"]["rx_bps"] == 300.0
    assert payload["totals"]["tx_bps"] == 150.0
    assert payload["totals"]["connections"] == 3


def test_map_keeps_dropped_edges_greyed_then_prunes() -> None:
    _, networks, graph = _setup()
    live = [_row(pid=100, rx=100, tx=50)]
    graph.update(live, live, networks, 1.0, now_ms=1_000_000)

    # No rows in the second snapshot: the edge is retained but inactive.
    graph.update(live, [], networks, 1.0, now_ms=1_010_000)
    retained = graph.snapshot(now_ms=1_010_000)
    assert len(retained["edges"]) == 1
    assert retained["edges"][0]["active"] is False
    assert retained["edges"][0]["recv_bytes"] == 100
    assert retained["edges"][0]["rx_bps"] == 0.0

    # Still inside the 30-second window.
    assert len(graph.snapshot(now_ms=1_029_999)["edges"]) == 1

    # One millisecond past the window: edge, process and target are gone.
    pruned = graph.snapshot(now_ms=1_030_001)
    assert pruned["edges"] == []
    assert pruned["processes"] == []
    assert pruned["targets"] == []

    # A returning connection reactivates the same key.
    graph.update(live, live, networks, 1.0, now_ms=1_040_000)
    again = graph.snapshot(now_ms=1_040_000)
    assert len(again["edges"]) == 1
    assert again["edges"][0]["active"] is True
    assert again["edges"][0]["last_seen_ms"] == 1_040_000


def test_map_groups_ipv4_mapped_and_unattributed_sockets() -> None:
    _, networks, graph = _setup()
    rows = [
        _row(pid=None, remote="::ffff:203.0.113.10", rx=10, tx=5),
        _row(pid=100, remote="203.0.113.10", local_port=50001, rx=20, tx=10),
    ]
    graph.update(rows, rows, networks, 1.0, now_ms=2_000_000)
    payload = graph.snapshot(now_ms=2_000_000)

    sources = {edge["source"] for edge in payload["edges"]}
    assert sources == {"pid:100", "unattributed"}
    assert len(payload["targets"]) == 1
    assert payload["targets"][0]["ip"] == "203.0.113.10"
    unattributed = next(
        node for node in payload["processes"] if node["key"] == "unattributed"
    )
    assert unattributed["pid"] is None
    assert unattributed["name"] == "unattributed"


def test_dns_cache_caches_positive_and_negative_answers() -> None:
    calls: list[str] = []

    def resolver(ip: str) -> str | None:
        calls.append(ip)
        if ip == "203.0.113.10":
            return "example.test."
        raise OSError("no PTR")

    cache = DnsCache(resolver=resolver, sync=True, clock=lambda: 0.0)
    assert cache.lookup("203.0.113.10") == "example.test"
    assert cache.lookup("203.0.113.10") == "example.test"
    assert cache.lookup("203.0.113.11") is None
    assert cache.lookup("203.0.113.11") is None
    assert calls == ["203.0.113.10", "203.0.113.11"]

    disabled = DnsCache(enabled=False, resolver=resolver, sync=True)
    assert disabled.lookup("203.0.113.10") is None
    assert calls == ["203.0.113.10", "203.0.113.11"]


def test_dns_cache_resolves_on_a_background_thread() -> None:
    called = threading.Event()
    calls: list[str] = []

    def resolver(ip: str) -> str | None:
        calls.append(ip)
        called.set()
        return "example.test"

    cache = DnsCache(resolver=resolver)
    try:
        assert cache.lookup("203.0.113.10") is None
        assert called.wait(2.0)
        name = None
        for _ in range(200):
            name = cache.lookup("203.0.113.10")
            if name is not None:
                break
            time.sleep(0.01)
        assert name == "example.test"
        assert cache.lookup("203.0.113.10") == "example.test"
        assert calls == ["203.0.113.10"]
    finally:
        cache.stop()
