from __future__ import annotations

import json
import threading
import urllib.request

from cuisle.map_server import make_map_server


class StubMonitor:
    def snapshot(self) -> dict:
        return {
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


def test_map_server_serves_page_api_and_icons() -> None:
    server = make_map_server(StubMonitor(), port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"
    try:
        with urllib.request.urlopen(f"{base}/api/map", timeout=2) as response:
            payload = json.load(response)
        assert payload["retention_s"] == 30
        assert payload["edges"] == []

        with urllib.request.urlopen(f"{base}/", timeout=2) as response:
            page = response.read().decode("utf-8")
        assert "Cuisle connection map" in page
        assert "/api/map" in page
        assert "/icon.svg" in page

        with urllib.request.urlopen(f"{base}/icon.svg", timeout=2) as response:
            assert b"<svg" in response.read()

        with urllib.request.urlopen(f"{base}/healthz", timeout=2) as response:
            assert json.load(response) == {"ok": True}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
