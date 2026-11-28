"""The HTTP interface: JSON over 127.0.0.1, a bearer token on every request.

    GET  /v1/health
    POST /v1/<adapter>/<operation with slashes for dots>   body: a JSON object

`POST /v1/mail/messages/search` runs the mail adapter's `messages.search`.
"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from huginn.core import Core
from huginn.errors import HuginnError

MAX_BODY_BYTES = 1_000_000
HOST = "127.0.0.1"
IDLE_SECONDS = 30


def make_server(core: Core, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "huginn"
        protocol_version = "HTTP/1.1"
        # A client that connects and then says nothing is dropped, not kept forever.
        timeout = IDLE_SECONDS

        def do_GET(self):  # noqa: N802 - the name http.server looks for
            self._handle(self._get)

        def do_POST(self):  # noqa: N802
            self._handle(self._post)

        def _get(self, role: str):
            if self.path != "/v1/health":
                raise HuginnError("not_found", "the only GET endpoint is /v1/health")
            return core.health()

        def _post(self, role: str):
            parts = self.path.strip("/").split("/")
            if len(parts) < 3 or parts[0] != "v1" or not all(parts):
                raise HuginnError("not_found", "endpoints look like /v1/<adapter>/<operation>")
            return core.call(role, parts[1], ".".join(parts[2:]), self._body())

        def _handle(self, action) -> None:
            try:
                self._check_host()
                role = core.role_for(self._bearer())
                self._send(200, action(role))
            except HuginnError as error:
                # The request body may be unread; a reused connection would parse it
                # as the start of the next request, so the connection ends here.
                self.close_connection = True
                self._send(error.status, error.to_json())
            except Exception:  # noqa: BLE001 - never let a bug print a traceback to a caller
                self.close_connection = True
                failure = HuginnError("source_error", "Huginn hit an internal error")
                self._send(500, failure.to_json())

        def _check_host(self) -> None:
            # A web page can be tricked into calling 127.0.0.1 under another name.
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                raise HuginnError("denied", "requests must be addressed to 127.0.0.1")

        def _bearer(self) -> str | None:
            scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
            return token.strip() if scheme.lower() == "bearer" and token.strip() else None

        def _body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise HuginnError("bad_request", "Content-Length is not a number") from None
            if length < 0:
                raise HuginnError("bad_request", "Content-Length cannot be negative")
            if length > MAX_BODY_BYTES:
                raise HuginnError("too_large", "the request body is too large")
            if length == 0:
                return {}
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                raise HuginnError("bad_request", "the request body is not JSON") from None
            if not isinstance(body, dict):
                raise HuginnError("bad_request", "the request body must be a JSON object")
            return body

        def _send(self, status: int, payload) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):  # noqa: A002 - signature set by http.server
            pass

    server = ThreadingHTTPServer((HOST, port), Handler)
    server.daemon_threads = True
    return server
