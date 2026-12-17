"""Local read-only trading dashboard.

    python -m dashboard.server [--host 127.0.0.1] [--port 8050]

Binds to localhost by default. It only reads the bar store, desk/risk state, journal and
the latest backtest report; trade actions stay on Telegram.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dashboard import api  # noqa: E402

STATIC = Path(__file__).resolve().parent / "static"


def resolve_static(path: str) -> Path | None:
    """Map a URL path to a file inside STATIC, refusing anything that escapes it."""
    rel = path.lstrip("/") or "index.html"
    target = (STATIC / rel).resolve()
    if STATIC.resolve() not in target.parents or not target.is_file():
        return None
    return target


def make_handler(src: api.Sources):
    routes = {
        "/api/status": lambda q: api.status(src, datetime.now(timezone.utc)),
        "/api/bars": lambda q: api.bars(src, int(q.get("minutes", ["600"])[0])),
        "/api/health": lambda q: api.data_health(src),
        "/api/backtest": lambda q: api.backtest(src),
        "/api/journal": lambda q: api.journal(src, int(q.get("limit", ["50"])[0])),
    }

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            if url.path in routes:
                try:
                    payload = routes[url.path](parse_qs(url.query))
                    body = json.dumps(payload, allow_nan=False).encode()
                    self._send(200, body, "application/json")
                except ValueError as e:
                    self._send(400, json.dumps({"error": str(e)}).encode(), "application/json")
                except Exception as e:  # keep the dashboard up; show the failure in the panel
                    self._send(500, json.dumps({"error": type(e).__name__}).encode(),
                               "application/json")
                return
            target = resolve_static(url.path)
            if target is None:
                self._send(404, b"not found", "text/plain")
                return
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self._send(200, target.read_bytes(), ctype)

        def log_message(self, fmt: str, *args) -> None:
            pass

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8050)
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(api.Sources()))
    print(f"dashboard on http://{args.host}:{args.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
