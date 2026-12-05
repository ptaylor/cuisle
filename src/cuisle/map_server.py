"""Loopback HTTP server for the live process-to-internet map."""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import urlsplit

from cuisle.server import ASSETS, _asset_bytes

LOG = logging.getLogger("cuisle.map_server")

MAP_HTML = "map.html"


def _map_html() -> bytes:
    return files("cuisle").joinpath(MAP_HTML).read_bytes()


class MapHandler(BaseHTTPRequestHandler):
    server_version = "CuisleMap"
    monitor: Any

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/":
            self._send(_map_html(), "text/html; charset=utf-8")
            return
        if path == "/healthz":
            self._json({"ok": True})
            return
        asset = path.lstrip("/")
        if asset in ASSETS:
            try:
                data = _asset_bytes(asset)
            except FileNotFoundError:
                self._json({"error": "icon not found"}, status=404)
                return
            self._send(data, ASSETS[asset])
            return
        if path == "/api/map":
            try:
                self._json(self.monitor.snapshot())
            except Exception as exc:
                LOG.exception("map snapshot failed")
                self._json({"error": str(exc)}, status=500)
            return
        self._json({"error": "not found"}, status=404)

    def _send(self, data: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, payload: Any, status: int = 200) -> None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send(data, "application/json; charset=utf-8", status)

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.debug("%s - %s", self.address_string(), fmt % args)


def make_map_server(
    monitor: Any, host: str = "127.0.0.1", port: int = 8788
) -> ThreadingHTTPServer:
    """Bind a map server; the caller owns the monitor's lifecycle."""
    handler = type("CuisleMapHandler", (MapHandler,), {"monitor": monitor})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
