from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from cuisle import cli as cli_module
from cuisle.cli import main


def env(tmp_path: Path) -> dict[str, str]:
    return {
        "CUISLE_CONFIG_DIR": str(tmp_path / "config"),
        "CUISLE_DATA_DIR": str(tmp_path / "data"),
        "CUISLE_LOG_DIR": str(tmp_path / "logs"),
    }


def test_paths_json(tmp_path: Path) -> None:
    result = CliRunner().invoke(main, ["paths", "--json"], env=env(tmp_path))
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["database"].endswith("cuisle.db")
    assert payload["config"].endswith("config.toml")


def test_status_without_database(tmp_path: Path) -> None:
    result = CliRunner().invoke(main, ["status"], env=env(tmp_path))
    assert result.exit_code == 0, result.output
    assert "No samples yet" in result.output


def test_config_show_creates_file(tmp_path: Path) -> None:
    result = CliRunner().invoke(main, ["config", "--show"], env=env(tmp_path))
    assert result.exit_code == 0, result.output
    assert "[general]" in result.output
    assert (tmp_path / "config" / "config.toml").is_file()


def test_history_without_database(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        main, ["history", "--metric", "cpu_pct"], env=env(tmp_path)
    )
    assert result.exit_code == 0, result.output
    assert "No samples yet" in result.output


def test_internet_json_sorts_by_rate(tmp_path: Path, monkeypatch) -> None:
    from cuisle.model import InternetProcess

    def fake_sample(_runner, _interval):
        return (
            [
                InternetProcess(
                    pid=1,
                    name="slow",
                    username="paul",
                    started_ms=1_700_000_000_000,
                    status="running",
                    connection_count=1,
                    recv_bytes=10,
                    sent_bytes=5,
                    rx_bps=1.0,
                    tx_bps=2.0,
                ),
                InternetProcess(
                    pid=2,
                    name="fast",
                    username="paul",
                    started_ms=1_700_000_000_000,
                    status="running",
                    connection_count=3,
                    recv_bytes=1000,
                    sent_bytes=500,
                    rx_bps=100.0,
                    tx_bps=50.0,
                ),
            ],
            2.0,
        )

    monkeypatch.setattr("cuisle.samplers.internet.sample_internet", fake_sample)
    result = CliRunner().invoke(main, ["internet", "--json"], env=env(tmp_path))
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["interval_s"] == 2.0
    assert [row["pid"] for row in payload["processes"]] == [2, 1]
    assert payload["processes"][0]["total_bps"] == 150.0
    assert payload["processes"][0]["started_ms"] == 1_700_000_000_000


def test_internet_once_takes_one_sample(tmp_path: Path, monkeypatch) -> None:
    from cuisle.model import InternetProcess

    calls: list[int] = []

    def fake_sample(_runner, _interval):
        calls.append(1)
        return (
            [
                InternetProcess(
                    pid=7,
                    name="browser",
                    username="paul",
                    started_ms=1_700_000_000_000,
                    status="running",
                    connection_count=1,
                    recv_bytes=10,
                    sent_bytes=5,
                    rx_bps=1.0,
                    tx_bps=2.0,
                )
            ],
            2.0,
        )

    monkeypatch.setattr("cuisle.samplers.internet.sample_internet", fake_sample)
    result = CliRunner().invoke(main, ["internet", "--once"], env=env(tmp_path))
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert "browser" in result.output


def test_map_json_prints_one_snapshot(tmp_path: Path, monkeypatch) -> None:
    payload = {
        "sampled_at_ms": 1_700_000_000_000,
        "interval_s": 2.0,
        "retention_s": 30,
        "dns_enabled": True,
        "processes": [],
        "targets": [],
        "edges": [],
        "totals": {
            "rx_bps": 0.0,
            "tx_bps": 0.0,
            "recv_bytes": 0,
            "sent_bytes": 0,
            "connections": 0,
        },
        "error": None,
        "stale": False,
    }
    monkeypatch.setattr(
        "cuisle.samplers.map.MapMonitor.sample_once", lambda self: None
    )
    monkeypatch.setattr(
        "cuisle.samplers.map.MapMonitor.snapshot", lambda self: payload
    )
    result = CliRunner().invoke(main, ["map", "--json"], env=env(tmp_path))
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["retention_s"] == 30


def test_dashboard_opens_browser_by_default(
    tmp_path: Path, monkeypatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("cuisle.server.is_running", lambda host, port: True)
    monkeypatch.setattr(cli_module.webbrowser, "open", lambda url: opened.append(url) or True)
    result = CliRunner().invoke(main, ["dashboard"], env=env(tmp_path))
    assert result.exit_code == 0, result.output
    assert opened
    assert opened[0].startswith("http://127.0.0.1:8787/")


def test_dashboard_no_open(tmp_path: Path, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr("cuisle.server.is_running", lambda host, port: True)
    monkeypatch.setattr(cli_module.webbrowser, "open", lambda url: opened.append(url) or True)
    result = CliRunner().invoke(main, ["dashboard", "--no-open"], env=env(tmp_path))
    assert result.exit_code == 0, result.output
    assert opened == []
