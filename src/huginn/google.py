"""Signing in to Google and calling its interfaces, with the standard library only.

Huginn uses its own Google client registration, which the user creates once
and hands over as the JSON file Google offers for a "Desktop app" client. The
sign-in is the standard one for installed programs: the user's browser opens
Google's consent page, and Google sends the browser back to a port Huginn
listens on for that moment, on 127.0.0.1 only.

Tokens are kept in a file only the user's account can read and are never
logged or returned to a caller.
"""

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from huginn import state
from huginn.errors import HuginnError

CLIENT_FILE = "google-client.json"
TOKEN_FILE = "google-token.json"  # noqa: S105 - a file name
TASKS_SCOPE = "https://www.googleapis.com/auth/tasks"
# Google withdraws the sign-in of a client left in testing status after this long.
TESTING_LIFETIME_DAYS = 7
HTTP_TIMEOUT = 30
# How long the sign-in's local listener waits on one quiet browser connection.
CALLBACK_IO_SECONDS = 5


def _http(request: urllib.request.Request) -> tuple[int, dict]:
    """One HTTPS exchange. Returns the status and the parsed JSON body, whatever the status."""
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:  # noqa: S310
            raw, status = response.read(), response.status
    except urllib.error.HTTPError as error:
        raw, status = error.read(), error.code
    except TimeoutError:
        raise HuginnError("timeout", "Google did not answer in time") from None
    except urllib.error.URLError as error:
        raise HuginnError("source_error", f"could not reach Google: {error.reason}") from None
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


def parse_client(text: str) -> dict:
    """The client registration in a file downloaded from Google, or ValueError.

    A Desktop app client's file wraps the fields in an "installed" object.
    """
    try:
        data = json.loads(text)
        client = data.get("installed") or data
        for key in ("client_id", "auth_uri", "token_uri"):
            if not isinstance(client[key], str) or not client[key]:
                raise KeyError(key)
    except (KeyError, TypeError, AttributeError):
        raise ValueError("not a Desktop app client file from Google") from None
    return client


class GoogleAuth:
    def __init__(self, home: Path | None = None, scope: str = TASKS_SCOPE):
        self._home = home or state.state_dir()
        self._scope = scope
        self._lock = threading.Lock()

    # -- stored state -------------------------------------------------------

    def client(self) -> dict:
        try:
            return parse_client((self._home / CLIENT_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise HuginnError(
                "adapter_unavailable",
                "no Google client is registered; run `huginn auth google --client <file>`",
            ) from None

    def token(self) -> dict | None:
        try:
            data = json.loads((self._home / TOKEN_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("refresh_token") else None

    def status(self) -> dict:
        """What `health` reports. No token material."""
        token = self.token()
        if token is None:
            return {"signed_in": False}
        age_days = (time.time() - token.get("signed_in_at", 0)) / 86400
        return {
            "signed_in": True,
            "signed_in_days_ago": round(age_days, 1),
            "days_left_if_testing_client": max(0.0, round(TESTING_LIFETIME_DAYS - age_days, 1)),
        }

    # -- tokens -------------------------------------------------------------

    def access_token(self, force_refresh: bool = False) -> str:
        with self._lock:
            return self._access_token(force_refresh)

    def _access_token(self, force_refresh: bool, retried: bool = False) -> str:
        token = self.token()
        if token is None:
            raise HuginnError(
                "adapter_unavailable", "not signed in to Google; run `huginn auth google`"
            )
        fresh = token.get("expires_at", 0) - 60 > time.time()
        if fresh and token.get("access_token") and not force_refresh:
            return token["access_token"]
        answer = self._token_request(
            self.client(),
            {"grant_type": "refresh_token", "refresh_token": token["refresh_token"]},
        )
        # `huginn auth google` runs as a separate program and may have stored a
        # new sign-in while Google was answering. That one wins: saving this
        # renewal over it would put the earlier account back.
        stored = self.token()
        if stored is None or stored["refresh_token"] != token["refresh_token"]:
            if retried:
                raise HuginnError("adapter_unavailable", "the Google sign-in changed; try again")
            return self._access_token(force_refresh, retried=True)
        token.update(access_token=answer["access_token"], expires_at=answer["expires_at"])
        self._save(token)
        return token["access_token"]

    def _token_request(self, client: dict, fields: dict) -> dict:
        """Ask Google for tokens. The answer is checked, and gains `expires_at`."""
        fields = {**fields, "client_id": client["client_id"]}
        if client.get("client_secret"):
            fields["client_secret"] = client["client_secret"]
        request = urllib.request.Request(  # noqa: S310 - the address comes from the client file
            client["token_uri"],
            data=urllib.parse.urlencode(fields).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        status, body = _http(request)
        if status != 200:
            if body.get("error") == "invalid_grant":
                raise HuginnError(
                    "adapter_unavailable",
                    "the Google sign-in has expired or was withdrawn; run `huginn auth google`",
                )
            raise HuginnError("source_error", f"Google refused the sign-in ({body.get('error')})")
        # Everything used later is checked here, so an odd answer is reported
        # as Google's fault and not as a crash further on.
        lifetime = body.get("expires_in", 3600)
        well_formed = (
            isinstance(body.get("access_token"), str)
            and body["access_token"]
            and isinstance(lifetime, int)
            and not isinstance(lifetime, bool)
            and lifetime > 0
            and isinstance(body.get("refresh_token", ""), str)
            and isinstance(body.get("scope", ""), str)
        )
        if not well_formed:
            raise HuginnError("source_error", "Google's sign-in answer was not in the usual form")
        return {**body, "expires_at": time.time() + lifetime}

    def _save(self, token: dict) -> None:
        # Into the same folder the token is read from.
        state.write_private(TOKEN_FILE, json.dumps(token), home=self._home)

    # -- the one-time browser sign-in -------------------------------------

    def sign_in(self, open_browser=webbrowser.open, timeout: float = 300.0) -> None:
        client = self.client()
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        expected_state = secrets.token_urlsafe(24)
        received: dict = {}

        class Handler(BaseHTTPRequestHandler):
            timeout = CALLBACK_IO_SECONDS

            def do_GET(self):  # noqa: N802
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if query.get("state", [""])[0] != expected_state:
                    self.send_error(400, "unexpected request")
                    return
                received.update({key: values[0] for key, values in query.items()})
                page = b"<p>Huginn is signed in. You can close this window.</p>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, format, *args):  # noqa: A002
                pass

        # Each connection is handled on its own thread and dropped if it goes
        # quiet, so one that connects and says nothing cannot hold up the real redirect.
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        server.timeout = 1.0
        redirect = f"http://127.0.0.1:{server.server_address[1]}"
        url = (
            client["auth_uri"]
            + "?"
            + urllib.parse.urlencode(
                {
                    "client_id": client["client_id"],
                    "redirect_uri": redirect,
                    "response_type": "code",
                    "scope": self._scope,
                    "state": expected_state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "access_type": "offline",
                    "prompt": "consent",
                }
            )
        )
        try:
            open_browser(url)
            deadline = time.monotonic() + timeout
            while not received and time.monotonic() < deadline:
                server.handle_request()
        finally:
            server.server_close()

        if not received:
            raise HuginnError("timeout", "the browser sign-in was not completed in time")
        if "code" not in received:
            raise HuginnError("denied", f"Google did not grant access ({received.get('error')})")
        answer = self._token_request(
            client,
            {
                "grant_type": "authorization_code",
                "code": received["code"],
                "code_verifier": verifier,
                "redirect_uri": redirect,
            },
        )
        if not answer.get("refresh_token"):
            raise HuginnError("source_error", "Google returned no long-lived token")
        granted = answer.get("scope", self._scope).split()
        if granted != [self._scope]:
            raise HuginnError(
                "denied", "Google granted a different permission than the one Huginn asked for"
            )
        self._save(
            {
                "refresh_token": answer["refresh_token"],
                "access_token": answer["access_token"],
                "expires_at": answer["expires_at"],
                "signed_in_at": time.time(),
                "scope": self._scope,
            }
        )


class GoogleApi:
    """Authenticated JSON calls to one Google interface."""

    def __init__(self, auth: GoogleAuth, base_url: str):
        self._auth = auth
        self._base = base_url.rstrip("/")

    def request(self, method: str, path: str, query: dict | None = None, body: dict | None = None):
        status, answer = self._send(method, path, query, body, self._auth.access_token())
        if status == 401:
            # The stored token was rejected early; get a new one and try once more.
            fresh = self._auth.access_token(force_refresh=True)
            status, answer = self._send(method, path, query, body, fresh)
        if 200 <= status < 300:
            return answer
        if status == 404:
            raise HuginnError("not_found", "Google has no such list or task")
        message = (
            answer.get("error", {}).get("status") if isinstance(answer.get("error"), dict) else ""
        )
        raise HuginnError("source_error", f"Google answered {status} {message or ''}".strip())

    def _send(self, method, path, query, body, token):
        url = self._base + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        request = urllib.request.Request(  # noqa: S310 - the base address is fixed by the adapter
            url,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        return _http(request)
