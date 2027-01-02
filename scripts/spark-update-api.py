#!/usr/bin/env python3
"""HTTP API for SparkBench update checks and one-click updates."""
from __future__ import annotations

import hmac
import importlib.util
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path("/opt/spark")
CORE = Path(__file__).resolve().parent / "spark-update.py"
TOKEN_PATHS = {"/api/update/apply", "/api/update/settings"}
TOKEN_SETUP = "sudo bash install/spark-install module core/update-api.sh"


def load_core() -> Any:
    spec = importlib.util.spec_from_file_location("spark_update", CORE)
    if spec is None or spec.loader is None:
        raise SystemExit("failed to load spark-update.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CORE_MOD = load_core()


def tokens_match(given: str, expected: str) -> bool:
    given_b = given.encode()
    expected_b = expected.encode()
    if len(given_b) != len(expected_b):
        hmac.compare_digest(expected_b, expected_b)
        return False
    return hmac.compare_digest(given_b, expected_b)


class Handler(BaseHTTPRequestHandler):
    # No CORS headers. The portal calls this API from its own origin.

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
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

    def _authorized(self) -> bool:
        expected = CORE_MOD.read_token()
        if not expected:
            self._json(503, {
                "ok": False,
                "error": f"no update token yet; run {TOKEN_SETUP}",
                "token_configured": False,
            })
            return False
        given = self.headers.get("X-Spark-Update-Token", "")
        if not tokens_match(given, expected):
            self._json(401, {
                "ok": False,
                "error": "update token required; save it in Settings (spark update token)",
                "token_configured": True,
            })
            return False
        return True

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path != "/api/update/status":
            self._json(404, {"ok": False, "error": "not found"})
            return
        CORE_MOD.refresh_if_stale()
        self._json(200, CORE_MOD.cached_status())

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"ok": False, "error": "Content-Type must be application/json"})
            return
        body = self._read_json()
        if body is None:
            self._json(400, {"ok": False, "error": "invalid JSON"})
            return
        if path == "/api/update/check":
            payload = CORE_MOD.check(force=True)
            self._json(200 if payload.get("ok", True) else 502, payload)
            return
        if path in TOKEN_PATHS and not self._authorized():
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
