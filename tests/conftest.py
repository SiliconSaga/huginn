import json
import os
import socket
import sys
import threading
import time
import uuid
from multiprocessing.connection import Client

import pytest

from huginn import state
from huginn.adapters.mail import MailAdapter
from huginn.journal import JsonLines
from huginn.link import MuninnLink

READ_ONLY_PERMISSIONS = ["accountsRead", "messagesRead", "nativeMessaging"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private state directory and relay address, with secrets generated."""
    monkeypatch.setenv("HUGINN_HOME", str(tmp_path))
    if sys.platform == "win32":
        address = rf"\\.\pipe\huginn-test-{uuid.uuid4().hex}"
    else:
        address = str(tmp_path / "relay.sock")
    monkeypatch.setenv("HUGINN_RELAY_ADDRESS", address)
    for name in (state.READ_TOKEN, state.WRITE_TOKEN, state.RELAY_SECRET):
        state.write_secret(name)
    return tmp_path


class FakeMuninn:
    """Speaks Muninn's side of the protocol from canned answers, with no Thunderbird or relay."""

    def __init__(self, answers=None, permissions=None, secret=None):
        self.answers = {
            "info": {
                "name": "muninn",
                "version": "0.1.0",
                "thunderbird": "160.0",
                "permissions": permissions or READ_ONLY_PERMISSIONS,
            },
            **(answers or {}),
        }
        self.seen = []
        key = secret or state.read_secret(state.RELAY_SECRET).encode("ascii")
        self.conn = Client(state.relay_address(), state.relay_family(), authkey=key)
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        try:
            while True:
                request = json.loads(self.conn.recv_bytes())
                self.seen.append(request)
                answer = self.answers.get(request["op"])
                if answer is None:
                    reply = {"error": {"code": "not_found", "message": "no such op"}}
                elif isinstance(answer, dict) and "error" in answer:
                    reply = answer
                else:
                    reply = {"result": answer}
                self.conn.send_bytes(json.dumps({"id": request["id"], **reply}).encode())
        except (EOFError, OSError):
            pass

    def arrive(self, *messages):
        event = {"event": "mail.arrived", "messages": list(messages)}
        self.conn.send_bytes(json.dumps(event).encode())

    def close(self):
        if sys.platform != "win32":
            # Closing alone does not wake a thread blocked in a read on a Unix socket.
            with socket.socket(fileno=os.dup(self.conn.fileno())) as raw:
                raw.shutdown(socket.SHUT_RDWR)
        self.conn.close()


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def mail(home):
    """A started link with a mail adapter on it; nothing connected yet."""
    secret = state.read_secret(state.RELAY_SECRET).encode("ascii")
    link = MuninnLink(state.relay_address(), state.relay_family(), secret)
    adapter = MailAdapter(link, JsonLines(home / "mail-arrivals.jsonl"))
    link.on_connect = adapter.on_connect
    link.on_disconnect = adapter.on_disconnect
    link.on_event = adapter.on_event
    link.start()
    yield adapter
    link.stop()
