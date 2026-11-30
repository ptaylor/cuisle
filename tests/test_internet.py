from __future__ import annotations

import ipaddress
import socket

import pytest
from conftest import FakeProcess, FakePsutil, FakeRunner, addr, fixture_text

from cuisle.samplers.internet import (
    aggregate,
    is_internet_address,
    local_networks,
    sample_internet,
)


def _row(
    pid: int | None = 100,
    local: str = "192.168.100.20",
    local_port: int | None = 50000,
    remote: str = "203.0.113.10",
    remote_port: int | None = 443,
    state: str = "ESTABLISHED",
    rx: int = 0,
    tx: int = 0,
    proto: str = "tcp4",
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


def _host() -> tuple[FakePsutil, list]:
    ps = FakePsutil(
        addrs={
            "en0": [
                addr(socket.AF_INET, "192.168.100.20", "255.255.255.0"),
                addr(socket.AF_INET6, "2001:db8:1::5", "ffff:ffff:ffff:ffff::"),
            ],
            "lo0": [addr(socket.AF_INET, "127.0.0.1", "255.0.0.0")],
        }
    )
    return ps, local_networks(ps)


def test_local_networks_convert_v4_and_v6_netmasks() -> None:
    _, networks = _host()
    assert any(
        network.version == 4 and ipaddress.ip_address("192.168.100.30") in network
        for network in networks
    )
    assert any(
        network.version == 6 and ipaddress.ip_address("2001:db8:1::99") in network
        for network in networks
    )


def test_is_internet_address_excludes_local_scopes() -> None:
    _, networks = _host()
    assert is_internet_address("203.0.113.10", networks) is True
    assert is_internet_address("192.168.100.30", networks) is False
    assert is_internet_address("127.0.0.1", networks) is False
    assert is_internet_address("169.254.10.1", networks) is False
    assert is_internet_address("224.0.0.251", networks) is False
    assert is_internet_address("fe80::1", networks) is False
    assert is_internet_address("2001:db8:1::99", networks) is False
    assert is_internet_address("2001:db8:2::99", networks) is True
    assert is_internet_address("*", networks) is False
    assert is_internet_address("::ffff:192.168.100.30", networks) is False
    assert is_internet_address("::ffff:203.0.113.10", networks) is True


def test_aggregate_keeps_only_off_link_sockets_and_clamps_resets() -> None:
    ps, networks = _host()
    ps.processes = [
        FakeProcess(100, "browser", user="paul"),
        FakeProcess(200, "sync", user="paul"),
    ]
    first = [
        _row(pid=100, local_port=50000, rx=1000, tx=500),
        _row(pid=100, local_port=50001, remote="192.168.100.30", rx=9999, tx=9999),
        _row(pid=100, local_port=50002, remote="127.0.0.1", rx=9999, tx=9999),
        _row(pid=100, local_port=50003, remote="*", remote_port=None, state="LISTEN"),
        _row(pid=100, local_port=50004, rx=5000, tx=5000),
        _row(pid=100, local_port=50006, proto="udp4", remote="*", remote_port=None, state="-", rx=100, tx=50),
        _row(pid=100, local_port=50007, proto="udp4", local="127.0.0.1", remote="*", remote_port=None, state="-", rx=100, tx=100),
        _row(pid=100, local_port=50008, proto="udp4", remote="*", remote_port=None, state="-", rx=0, tx=0),
        _row(pid=200, local_port=60000, remote="203.0.113.20", rx=2000, tx=1000),
        _row(pid=200, local_port=60001, remote="203.0.113.21", rx=1000, tx=1000),
        _row(pid=None, local_port=60002, rx=9999, tx=9999),
    ]
    second = [
        _row(pid=100, local_port=50000, rx=1120, tx=560),
        _row(pid=100, local_port=50001, remote="192.168.100.30", rx=10000, tx=10000),
        _row(pid=100, local_port=50002, remote="127.0.0.1", rx=10000, tx=10000),
        _row(pid=100, local_port=50003, remote="*", remote_port=None, state="LISTEN"),
        _row(pid=100, local_port=50005, remote="203.0.113.30", rx=300, tx=100),
        _row(pid=100, local_port=50006, proto="udp4", remote="*", remote_port=None, state="-", rx=300, tx=90),
        _row(pid=100, local_port=50007, proto="udp4", local="127.0.0.1", remote="*", remote_port=None, state="-", rx=100, tx=100),
        _row(pid=100, local_port=50008, proto="udp4", remote="*", remote_port=None, state="-", rx=0, tx=0),
        _row(pid=200, local_port=60000, remote="203.0.113.20", rx=2000, tx=1000),
        _row(pid=200, local_port=60001, remote="203.0.113.21", rx=10, tx=10),
        _row(pid=None, local_port=60002, rx=10000, tx=10000),
    ]

    rows = {row.pid: row for row in aggregate(first, second, networks, 2.0, ps)}

    assert set(rows) == {100, 200, None}
    browser = rows[100]
    assert browser.name == "browser"
    assert browser.username == "paul"
    assert browser.started_ms == 1_700_000_000_000
    # One delta socket, one opened mid-interval, and one peerless UDP flow.
    assert browser.connection_count == 3
    assert browser.recv_bytes == 1720
    assert browser.sent_bytes == 750
    assert browser.rx_bps == pytest.approx(160.0)
    assert browser.tx_bps == pytest.approx(50.0)
    assert browser.total_bps == pytest.approx(210.0)

    sync = rows[200]
    assert sync.connection_count == 2
    assert sync.recv_bytes == 2010
    assert sync.sent_bytes == 1010
    assert sync.rx_bps == 0.0  # counter reset is clamped, not a spike
    assert sync.tx_bps == 0.0

    unattributed = rows[None]
    assert unattributed.name == "unattributed"
    assert unattributed.connection_count == 1
    assert unattributed.recv_bytes == 10000
    assert unattributed.rx_bps == pytest.approx(0.5)


def test_sample_internet_reads_two_netstat_snapshots(monkeypatch) -> None:
    tcp = fixture_text("netstat_tcp.txt")
    udp = fixture_text("netstat_udp.txt")
    runner = FakeRunner(
        {
            ("netstat", "-anv", "-p", "tcp"): tcp,
            ("netstat", "-anv", "-p", "udp"): udp,
        }
    )
    ps, _ = _host()
    ps.processes = [FakeProcess(769, "browser")]
    ticks = iter([10.0, 12.0])
    monkeypatch.setattr("cuisle.samplers.internet.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "cuisle.samplers.internet.time.monotonic", lambda: next(ticks)
    )

    rows, elapsed = sample_internet(runner, 2, ps)

    assert elapsed == 2.0
    # The sanitised fixture keeps some over-long placeholder remotes that are
    # not valid IP addresses; those must be skipped without dropping the rest.
    assert any(row.pid == 769 and row.name == "browser" for row in rows)


def test_sample_internet_reports_netstat_failure() -> None:
    with pytest.raises(RuntimeError):
        sample_internet(FakeRunner(), 1)
