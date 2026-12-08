"""Standard-library HTTP server: routing, JSON, auth, consistent errors."""

from __future__ import annotations

import json
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .errors import PetMealError

MAX_BODY = 2_000_000


class Router:
    def __init__(self):
        self.routes: list[tuple[str, re.Pattern, object]] = []

    def add(self, method: str, pattern: str, fn) -> None:
        self.routes.append((method, re.compile("^" + pattern + "$"), fn))

    def match(self, method: str, path: str):
        allowed = set()
        for m, rx, fn in self.routes:
            hit = rx.match(path)
            if hit:
                if m == method:
                    return fn, hit.groupdict()
                allowed.add(m)
        return None, allowed


class Auth:
    """Header-based auth for the local services.

    Central: optional token (X-Central-Token).  Station: station id must match
    (X-Station-Id) and, if configured, a token (X-Station-Token).
    """

    def __init__(self, app_obj):
        self.app = app_obj
        self.kind = app_obj.kind

    def check(self, headers) -> None:
        from .errors import ValidationError

        station_id = None
        if self.kind == "station":
            station_id = headers.get("X-Station-Id")
            if station_id != self.app.station_id:
                raise ValidationError(
                    "X-Station-Id does not match this station",
                    details={"expected": self.app.station_id},
                )
            token = self.app.config("auth_token")
            if token and headers.get("X-Station-Token") != token:
                raise ValidationError("invalid station token")
        elif self.kind == "central":
            token = self.app.config("auth_token")
            if token and headers.get("X-Central-Token") != token:
                raise ValidationError("invalid central token")

    def check_write(self, headers) -> None:
        # Requests that write state require the write token when configured.
        self.check(headers)


def make_handler(router: Router, app_obj, auth: Auth, access_log: bool = False):
    class Handler(BaseHTTPRequestHandler):
        server_version = "petmeal/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if access_log:
                sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _send(self, status: int, payload) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_body(self):
            length = self.headers.get("Content-Length")
            if length is None:
                raise PetMealError("request body is required", details={"field": "body"})
            try:
                n = int(length)
            except ValueError:
                raise PetMealError("invalid Content-Length")
            if n <= 0:
                raise PetMealError("request body is required")
            if n > MAX_BODY:
                raise PetMealError("request body too large", details={"max": MAX_BODY})
            raw = self.rfile.read(n)
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
            if ctype and ctype not in ("application/json", "text/json"):
                raise PetMealError(
                    "Content-Type must be application/json",
                    details={"got": ctype},
                )
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                from .errors import ValidationError

                raise ValidationError("request body is not valid JSON",
                                      details={"reason": str(exc)})

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
            path = parsed.path
            if path == "/healthz":
                self._send(200, {"ok": True, "kind": app_obj.kind})
                return
            fn, meta = router.match(method, path)
            if fn is None:
                if isinstance(meta, set) and meta:
                    self._send(405, {"error": "method_not_allowed", "allowed": sorted(meta)})
                else:
                    self._send(404, {"error": "not_found", "path": path})
                return
            try:
                auth.check(self.headers)
                body = self._read_body() if method in ("POST", "PUT", "PATCH") else None
                result = fn(body, meta, query, self.headers)
                if isinstance(result, tuple):
                    status, payload = result
                else:
                    status, payload = 200, result
                self._send(status, payload)
            except PetMealError as exc:
                self._send(exc.status, exc.payload())
            except ValueError as exc:
                self._send(422, {"error": "validation", "message": str(exc)})
            except Exception as exc:  # noqa: BLE001 - last resort, no internals to client
                traceback.print_exc(file=sys.stderr)
                self._send(500, {"error": "internal_error", "message": str(exc)})

        def do_GET(self):  # noqa: N802
            self._dispatch("GET")

        def do_POST(self):  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self):  # noqa: N802
            self._dispatch("PUT")

        def do_DELETE(self):  # noqa: N802
            self._dispatch("DELETE")

        def do_PATCH(self):  # noqa: N802
            self._dispatch("PATCH")

    return Handler


def serve(app_obj, router: Router, host: str, port: int, access_log: bool = False):
    auth = Auth(app_obj)
    handler = make_handler(router, app_obj, auth, access_log)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd
