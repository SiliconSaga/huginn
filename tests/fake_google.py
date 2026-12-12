"""A stand-in for Google's sign-in and Tasks endpoints, holding lists and tasks in memory."""

import base64
import hashlib
import json
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeGoogle:
    def __init__(self):
        self.lists = {"L1": "Agent test", "L2": "My Tasks"}
        self.tasks = {"L1": {}, "L2": {}}
        self.requests = []  # (method, path, body)
        self.queries = []  # the query string of each, as a dict
        self.refresh_tokens = {"refresh-1"}
        self.access_tokens = set()
        self.codes = {}  # code -> challenge
        self.granted_scope = "https://www.googleapis.com/auth/tasks"
        self.token_answer = None  # set to answer a renewal with something else
        self.before_token_answer = None  # set to run something while a renewal is in flight
        self._next = 1
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                fake._route(self, "GET")

            def do_POST(self):  # noqa: N802
                fake._route(self, "POST")

            def do_PATCH(self):  # noqa: N802
                fake._route(self, "PATCH")

            def do_DELETE(self):  # noqa: N802
                fake._route(self, "DELETE")

            def log_message(self, format, *args):  # noqa: A002
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def client_file(self) -> str:
        return json.dumps(
            {
                "installed": {
                    "client_id": "client-1",
                    "client_secret": "not-really-secret",
                    "auth_uri": self.url + "/auth",
                    "token_uri": self.url + "/token",
                }
            }
        )

    def add_task(self, list_id, **fields) -> dict:
        task = {
            "id": f"T{self._next}",
            "status": "needsAction",
            "updated": f"2026-11-28T10:00:{self._next:02d}.000Z",
            **fields,
        }
        self._next += 1
        self.tasks[list_id][task["id"]] = task
        return task

    def new_access_token(self) -> str:
        token = f"access-{len(self.access_tokens) + 1}"
        self.access_tokens = {token}  # issuing a new one retires the old
        return token

    # -- routing ------------------------------------------------------------

    def _route(self, handler, method):
        parsed = urllib.parse.urlparse(handler.path)
        query = {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items()}
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        if parsed.path == "/token":
            return self._token(handler, dict(urllib.parse.parse_qsl(raw.decode())))
        body = json.loads(raw) if raw else None
        self.requests.append((method, parsed.path, body))
        self.queries.append(query)
        bearer = (handler.headers.get("Authorization") or "").removeprefix("Bearer ")
        if bearer not in self.access_tokens:
            return self._send(handler, 401, {"error": {"status": "UNAUTHENTICATED"}})
        parts = parsed.path.removeprefix("/tasks/v1/").split("/")
        if method == "DELETE":
            return self._send(handler, 500, {"error": {"status": "A_DELETE_WAS_SENT"}})
        if parts == ["users", "@me", "lists"]:
            items = [{"id": key, "title": title} for key, title in self.lists.items()]
            return self._send(handler, 200, {"items": items})
        if parts[0] != "lists" or parts[1] not in self.lists:
            return self._send(handler, 404, {"error": {"status": "NOT_FOUND"}})
        tasks = self.tasks[parts[1]]
        if len(parts) == 3 and method == "GET":
            items = list(tasks.values())
            if query.get("showCompleted") != "true":
                items = [task for task in items if task["status"] != "completed"]
            if query.get("updatedMin"):
                since = datetime.fromisoformat(query["updatedMin"])
                items = [t for t in items if datetime.fromisoformat(t["updated"]) >= since]
            return self._send(handler, 200, {"items": items})
        if len(parts) == 3 and method == "POST":
            return self._send(handler, 200, self.add_task(parts[1], **body))
        if len(parts) == 5 and parts[4] == "move" and method == "POST" and parts[3] in tasks:
            to = query.get("destinationTasklist")
            if to not in self.lists:
                return self._send(handler, 404, {"error": {"status": "NOT_FOUND"}})
            self.tasks[to][parts[3]] = tasks.pop(parts[3])
            return self._send(handler, 200, self.tasks[to][parts[3]])
        if len(parts) == 4 and parts[3] in tasks:
            if method == "PATCH":
                tasks[parts[3]].update(body)
                if body.get("status") == "completed":
                    tasks[parts[3]]["completed"] = "2026-11-28T12:00:00.000Z"
            return self._send(handler, 200, tasks[parts[3]])
        return self._send(handler, 404, {"error": {"status": "NOT_FOUND"}})

    def _token(self, handler, form):
        if form.get("grant_type") == "refresh_token":
            if form.get("refresh_token") not in self.refresh_tokens:
                return self._send(handler, 400, {"error": "invalid_grant"})
            if self.before_token_answer is not None:
                self.before_token_answer()
            answer = {"access_token": self.new_access_token(), "expires_in": 3600}
            return self._send(handler, 200, self.token_answer or answer)
        challenge = self.codes.pop(form.get("code"), None)
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        if challenge != base64.urlsafe_b64encode(digest).rstrip(b"=").decode():
            return self._send(handler, 400, {"error": "invalid_grant"})
        self.refresh_tokens.add("refresh-2")
        return self._send(
            handler,
            200,
            {
                "access_token": self.new_access_token(),
                "refresh_token": "refresh-2",
                "expires_in": 3600,
                "scope": self.granted_scope,
            },
        )

    @staticmethod
    def _send(handler, status, payload):
        data = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
