"""The two listeners, both on loopback.

- The webhook (RING_PORT): POST /ring from the Pebble app, signed. Publish this one to
  the tailnet (tailscale serve); the phone reaches it from there.
- The apps' side (RING_API_PORT): GET /v1/ring?app=NAME&after=N&timeout=S for the
  bridges on this machine, and GET/POST /v1/settings ({"transcriber": "openai"|"phone"}). Keep it unpublished: it hands out what you said.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .ring import MAX_BODY, Ring

log = logging.getLogger("indexring")

MAX_WAIT = 60


def _send(h: BaseHTTPRequestHandler, status: int, body: dict) -> None:
    data = json.dumps(body, separators=(",", ":")).encode()
    h.send_response(status)
    h.send_header("content-type", "application/json")
    h.send_header("content-length", str(len(data)))
    h.send_header("cache-control", "no-store")
    h.end_headers()
    h.wfile.write(data)


def serve_webhook(ring: Ring, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlsplit(self.path).path.rstrip("/") in ("", "/health"):
                return _send(self, 200, {"ok": True})
            _send(self, 404, {"error": "not found"})

        def do_POST(self):
            if urlsplit(self.path).path.rstrip("/") != "/ring":
                self.close_connection = True
                return _send(self, 404, {"error": "not found"})
            n = int(self.headers.get("content-length") or 0)
            if n > MAX_BODY:
                self.close_connection = True
                status, message = 413, "too large"
            else:
                try:
                    status, message = ring.receive(self.headers, self.rfile.read(n))
                except Exception:
                    log.exception("webhook failed")
                    status, message = 500, "the ring service failed; see its log"
            if status >= 400:
                log.warning("webhook refused: %s", message)
            _send(self, status, {"ok": status < 400, "message": message})

        def log_message(self, fmt, *args):
            pass  # receive() logs what matters

    return ThreadingHTTPServer((host, port), Handler)


def serve_api(ring: Ring, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            q = parse_qs(url.query)
            if url.path.rstrip("/") == "/v1/health":
                return _send(self, 200, {"ok": True, "transcribes": "openai" if ring.transcribe else "app"})
            if url.path.rstrip("/") == "/v1/settings":
                return _send(self, 200, ring.settings())
            if url.path.rstrip("/") != "/v1/ring":
                return _send(self, 404, {"error": "not found"})
            try:
                after = max(0, int((q.get("after") or ["0"])[0]))
                timeout = min(MAX_WAIT, max(0.0, float((q.get("timeout") or ["0"])[0])))
            except ValueError:
                return _send(self, 400, {"error": "after and timeout are numbers"})
            app = (q.get("app") or [""])[0][:40]
            _send(self, 200, ring.wait(after, timeout, app))

        def do_POST(self):
            if urlsplit(self.path).path.rstrip("/") != "/v1/settings":
                return _send(self, 404, {"error": "not found"})
            try:
                n = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
                return _send(self, 200, ring.set_transcriber(str(body.get("transcriber", ""))))
            except (ValueError, AttributeError) as e:
                return _send(self, 400, {"error": str(e)})

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

    return ThreadingHTTPServer((host, port), Handler)
