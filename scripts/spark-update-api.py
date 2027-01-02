#!/usr/bin/env python3
"""HTTP API for SparkBench update checks and one-click updates."""
from __future__ import annotations

import importlib.util
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path("/opt/spark")
CORE = Path(__file__).resolve().parent / "spark-update.py"


def load_core() -> Any:
    spec = importlib.util.spec_from_file_location("spark_update", CORE)
    if spec is None or spec.loader is None:
        raise SystemExit("failed to load spark-update.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CORE_MOD = load_core()


class Handler(BaseHTTPRequestHandler):
    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode())
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path != "/api/update/status":
            self._json(404, {"ok": False, "error": "not found"})
            return
        CORE_MOD.refresh_if_stale()
        self._json(200, CORE_MOD.cached_status())

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        body = self._read_json()
        if body is None:
            self._json(400, {"ok": False, "error": "invalid JSON"})
            return
        if path == "/api/update/check":
            payload = CORE_MOD.check(force=True)
            self._json(200 if payload.get("ok", True) else 502, payload)
            return
        if path == "/api/update/apply":
            payload = CORE_MOD.apply_update(from_api=True)
            self._json(200 if payload.get("ok") else 409, payload)
            return
        if path == "/api/update/settings":
            if "auto_update" not in body:
                self._json(400, {"ok": False, "error": "auto_update required"})
                return
            self._json(200, CORE_MOD.set_auto_update(bool(body.get("auto_update"))))
            return
        if path == "/api/update/dismiss":
            self._json(200, CORE_MOD.dismiss())
            return
        self._json(404, {"ok": False, "error": "not found"})

    def log_message(self, *_args: object) -> None:
        return


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--serve":
        ThreadingHTTPServer(("127.0.0.1", 8771), Handler).serve_forever()
        return 0
    print(json.dumps(CORE_MOD.cached_status(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
