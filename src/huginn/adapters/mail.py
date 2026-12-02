"""The mail adapter: every account Thunderbird syncs, reached through Muninn.

Operations are Muninn's, passed through unchanged. The adapter adds three things
of its own: it refuses to serve mail when Muninn holds a permission it should
not, it keeps the arrival journal, and it answers `arrivals.list` from it.
"""

import threading

from huginn.errors import HuginnError
from huginn.journal import JsonLines, now_iso
from huginn.link import MuninnLink

# Everything Muninn may ever be granted. A connected Muninn holding anything
# else, above all a permission to send or delete, is not served.
ALLOWED_PERMISSIONS = frozenset(
    {
        "accountsRead",
        "messagesRead",
        "messagesMove",
        "messagesUpdate",
        "messages.save",
        "nativeMessaging",
        # Wakes Muninn's background script once a minute to retry the connection.
        "alarms",
    }
)

PASS_THROUGH_OPS = {
    "accounts.list": "read",
    "folders.list": "read",
    "messages.search": "read",
    "messages.get": "read",
}

ARRIVAL_FIELDS = ("account", "folder", "message_id", "date", "author", "subject")
MAX_FIELD_CHARS = 1000
MAX_ARRIVALS_PER_CALL = 500


class MailAdapter:
    name = "mail"

    def __init__(self, link: MuninnLink, journal: JsonLines):
        self.ops = {**PASS_THROUGH_OPS, "arrivals.list": "read"}
        self._link = link
        self._journal = journal
        self._lock = threading.Lock()
        self._available = False
        self._reason = "Muninn has not connected; is Thunderbird running?"
        self._muninn: dict | None = None
        self._down_since: str | None = None

    # -- called by the link -------------------------------------------------

    def on_connect(self, accept) -> None:
        """Look at the Muninn that just connected; call `accept` if it may be served."""
        try:
            info = self._link.request("info", {}, timeout=10.0, vetting=True)
        except HuginnError as error:
            self._set_unavailable(f"Muninn connected but did not identify itself: {error.message}")
            return
        if not isinstance(info, dict) or not isinstance(info.get("permissions"), list):
            self._set_unavailable("Muninn connected but did not report its permissions")
            return
        extra = sorted(set(map(str, info["permissions"])) - ALLOWED_PERMISSIONS)
        if extra:
            self._set_unavailable(
                "Muninn holds permissions it must not have: " + ", ".join(extra), muninn=info
            )
            return
        with self._lock:
            down_since = self._down_since or self._journal.last_at
            # Mail that arrived while nothing was listening was never reported. The
            # marker is written before mail is served, so it always precedes the
            # arrivals of this connection; if it cannot be written, mail stays off.
            try:
                self._journal.append({"kind": "gap", "down_since": down_since})
            except OSError as error:
                self._available, self._muninn = False, info
                self._reason = f"the arrival journal cannot be written: {error.strerror}"
                return
            # The link serves no request on this connection until told to.
            accept()
            self._available, self._reason, self._muninn = True, None, info

    def on_disconnect(self) -> None:
        with self._lock:
            self._down_since = now_iso()
        self._set_unavailable("Muninn disconnected; is Thunderbird running?")

    def on_event(self, message: dict) -> None:
        if message.get("event") != "mail.arrived":
            return
        with self._lock:
            if not self._available:
                return
        arrivals = message.get("messages")
        if not isinstance(arrivals, list):
            return
        try:
            for item in arrivals:
                if isinstance(item, dict):
                    self._journal.append(self._arrival_entry(item))
        except OSError as error:
            # An arrival that cannot be recorded is a gap; say so rather than go on silently.
            self._set_unavailable(f"the arrival journal cannot be written: {error.strerror}")

    # -- called by the core -------------------------------------------------

    def health(self) -> dict:
        with self._lock:
            report = {"available": self._available}
            if self._reason:
                report["reason"] = self._reason
            if self._muninn:
                report["muninn"] = {
                    key: self._muninn.get(key)
                    for key in ("version", "thunderbird", "permissions")
                    if key in self._muninn
                }
            report["last_arrival_number"] = self._journal.last_number
            return report

    def call(self, op: str, params: dict):
        if op == "arrivals.list":
            return self._arrivals(params)
        with self._lock:
            available, reason = self._available, self._reason
        if not available:
            raise HuginnError("adapter_unavailable", reason or "mail is unavailable")
        return self._link.request(op, params)

    # -- internals ----------------------------------------------------------

    def _arrivals(self, params: dict) -> dict:
        after = params.get("after", 0)
        limit = params.get("limit", 100)
        if not isinstance(after, int) or not isinstance(limit, int) or after < 0 or limit < 1:
            raise HuginnError("bad_request", "'after' and 'limit' must be whole numbers")
        limit = min(limit, MAX_ARRIVALS_PER_CALL)
        entries = self._journal.after(after, limit)
        return {
            "entries": entries,
            "last_number": entries[-1]["n"] if entries else after,
            "more": bool(entries) and entries[-1]["n"] < self._journal.last_number,
        }

    def _set_unavailable(self, reason: str, muninn: dict | None = None) -> None:
        with self._lock:
            self._available, self._reason, self._muninn = False, reason, muninn

    @staticmethod
    def _arrival_entry(item: dict) -> dict:
        entry = {"kind": "arrival"}
        for key in ARRIVAL_FIELDS:
            value = item.get(key)
            if isinstance(value, str):
                entry[key] = value[:MAX_FIELD_CHARS]
        if not entry.get("message_id"):
            entry.pop("message_id", None)
            entry["no_message_id"] = True
        return entry
