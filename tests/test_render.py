from __future__ import annotations

import time

from cuisle import db, render
from cuisle.config import Config


def test_render_status(sample_db: Config) -> None:
    conn = db.connect(sample_db.db_path, readonly=True)
    try:
        snapshot = db.status_snapshot(conn, int(time.time() * 1000) - 3_600_000)
    finally:
        conn.close()
    text = render.render_status(snapshot)
    assert "ACTIVE LINK" in text
    assert "NETWORK HEALTH" in text
    assert "THROUGHPUT" in text
    assert "en0" in text


def test_render_empty() -> None:
    assert "No samples" in render.render_status({})


def test_render_doctor() -> None:
    text = render.render_doctor([{"name": "macOS", "status": "ok", "detail": "Darwin"}])
    assert "macOS" in text
    assert "Darwin" in text


def test_render_internet() -> None:
    text = render.render_internet(
        [
            {
                "pid": 42,
                "name": "browser",
                "username": "paul",
                "started_ms": 1_700_000_000_000,
                "connection_count": 3,
                "recv_bytes": 2048,
                "sent_bytes": 1024,
                "rx_bps": 1200.0,
                "tx_bps": 300.0,
                "total_bps": 1500.0,
            },
            {
                "pid": None,
                "name": "unattributed",
                "username": None,
                "started_ms": None,
                "connection_count": 1,
                "recv_bytes": 10,
                "sent_bytes": 5,
                "rx_bps": 1.0,
                "tx_bps": 2.0,
                "total_bps": 3.0,
            },
        ]
    )
    assert "PROCESS" in text
    assert "browser" in text
    assert "42" in text
    assert "unattributed" in text
    assert "2.0 KiB" in text
    assert "1.2 kbps" in text
    assert "STARTED" in text


def test_internet_widths_stay_fixed_between_refreshes() -> None:
    first = [
        {
            "pid": 42,
            "name": "a-short-name",
            "username": "paul",
            "started_ms": 1_700_000_000_000,
            "connection_count": 1,
            "recv_bytes": 10,
            "sent_bytes": 5,
            "rx_bps": 1.0,
            "tx_bps": 2.0,
            "total_bps": 3.0,
        }
    ]
    second = [
        {
            "pid": 43,
            "name": "a-much-longer-process-name",
            "username": "paul",
            "started_ms": 1_700_000_000_000,
            "connection_count": 20,
            "recv_bytes": 10 << 30,
            "sent_bytes": 5 << 30,
            "rx_bps": 9_000_000_000.0,
            "tx_bps": 1_000_000_000.0,
            "total_bps": 10_000_000_000.0,
        }
    ]
    widths = render.internet_widths(first, width=200)
    first_text = render.render_internet(first, widths)
    second_text = render.render_internet(second, widths)
    first_rule = first_text.splitlines()[1]
    second_rule = second_text.splitlines()[1]
    assert first_rule == second_rule
    assert len(first_text.splitlines()[0]) == len(second_text.splitlines()[0])
    # Numeric columns compact to the frozen width instead of showing an ellipsis.
    assert "9.0G" in second_text
    assert "10G" in second_text
    for line in second_text.splitlines()[2:]:
        assert "…" not in line[-60:]


def test_render_history() -> None:
    text = render.render_history(
        [{"ts": 1_700_000_000_000, "value": 12.5, "min": 10.0, "max": 15.0, "n": 3}],
        "cpu_pct",
        "5m",
    )
    assert "CPU_PCT" in text
    assert "5m" in text
    assert "12.5%" in text
    assert "MIN" in text
    assert "MAX" in text
