"""Cases found in review: failures part-way through, and requests shaped to slip past a check."""

import http.client
import json
import socket
import subprocess
import sys
import threading
from multiprocessing.connection import Client

import pytest
from conftest import FakeMuninn, wait_for

from huginn import link as link_module
from huginn import state
from huginn.core import Core
from huginn.errors import HuginnError
from huginn.journal import JsonLines
from huginn.server import make_server


def test_an_entry_cannot_override_its_number_or_time(tmp_path):
    journal = JsonLines(tmp_path / "log.jsonl")
    record = journal.append({"n": 0, "at": "long ago", "kind": "x"})
    assert record["n"] == 1 and record["at"] != "long ago"
    assert journal.after(0, 10) == [record]


def test_a_line_cut_short_does_not_swallow_the_next_record(tmp_path):
    path = tmp_path / "log.jsonl"
    JsonLines(path).append({"kind": "whole"})
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"n": 2, "kind": "cut sh')
    journal = JsonLines(path)
    journal.append({"kind": "after"})
    assert [entry["kind"] for entry in JsonLines(path).after(0, 10)] == ["whole", "after"]


def test_a_failed_write_does_not_advance_the_number(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where a folder is needed")
    journal = JsonLines(blocker / "log.jsonl")
    with pytest.raises(OSError):
        journal.append({"kind": "x"})
    assert journal.last_number == 0 and journal.last_at is None


def test_a_line_that_is_not_valid_text_is_skipped_alone(tmp_path):
    path = tmp_path / "log.jsonl"
    JsonLines(path).append({"kind": "før"})
    with path.open("ab") as handle:
        handle.write(b'{"n": 2, "kind": "\xff\xfe"}\n')
    journal = JsonLines(path)
    assert journal.last_number == 1
    journal.append({"kind": "after"})
    assert [entry["kind"] for entry in JsonLines(path).after(0, 10)] == ["før", "after"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows access lists")
def test_make_private_removes_grants_to_other_accounts(tmp_path):
    folder = tmp_path / "state"
    folder.mkdir()
    icacls = r"C:\Windows\System32\icacls.exe"
    # S-1-1-0 is Everyone.
    subprocess.run([icacls, str(folder), "/grant", "*S-1-1-0:(OI)(CI)R"], check=True)
    before = subprocess.run([icacls, str(folder)], capture_output=True, check=True).stdout
    state.make_private(folder)
    after = subprocess.run([icacls, str(folder)], capture_output=True, check=True).stdout
    assert len(after.splitlines()) < len(before.splitlines())
    (folder / "inside.txt").write_text("still writable by the user")


def test_an_empty_secret_file_is_replaced_not_kept(home):
    (home / state.READ_TOKEN).write_text("")
    state.ensure_secret(state.READ_TOKEN)
    assert len(state.read_secret(state.READ_TOKEN)) >= 32
    assert not list(home.glob("*.tmp"))


def test_mail_stays_off_when_the_gap_marker_cannot_be_written(mail, monkeypatch):
    real_append = mail._journal.append
    disk = {"full": True}

    def append(entry):
        if disk["full"]:
            raise OSError(28, "No space left on device")
        return real_append(entry)

    monkeypatch.setattr(mail._journal, "append", append)
    FakeMuninn()
    assert wait_for(lambda: "cannot be written" in mail.health().get("reason", ""))
    assert mail.health()["available"] is False

    # The accept loop survived: a later connection is still adopted.
    disk["full"] = False
    FakeMuninn()
    assert wait_for(lambda: mail.health()["available"])


def test_a_replacing_connection_is_vetted_before_it_is_served(mail):
    FakeMuninn()
    assert wait_for(lambda: mail.health()["available"])
    FakeMuninn(permissions=["messagesRead", "compose.send"])
    assert wait_for(lambda: "compose.send" in mail.health().get("reason", ""))
    assert mail.health()["available"] is False


def test_a_client_that_never_answers_the_secret_check_holds_nobody_up(mail):
    # What another account on the machine could do: open the relay socket and say nothing.
    silent = [Client(state.relay_address(), state.relay_family()) for _ in range(3)]
    try:
        # Connecting is on a thread: were the silent ones in the way, it would never return.
        connecting = threading.Thread(target=FakeMuninn, daemon=True)
        connecting.start()
        connecting.join(3)
        assert not connecting.is_alive(), "the real relay was kept waiting"
        assert wait_for(lambda: mail.health()["available"], timeout=3)
    finally:
        for conn in silent:
            conn.close()


def test_a_flood_of_silent_clients_is_turned_away_and_the_relay_still_gets_in(mail, monkeypatch):
    monkeypatch.setattr(link_module, "HANDSHAKE_SECONDS", 0.5)
    crowd = [
        Client(state.relay_address(), state.relay_family())
        for _ in range(link_module.MAX_GREETINGS + 4)
    ]
    try:
        # Once the silent ones have timed out there is room again.
        assert wait_for(lambda: mail._link._greetings._value == link_module.MAX_GREETINGS)
        FakeMuninn()
        assert wait_for(lambda: mail.health()["available"])
    finally:
        for conn in crowd:
            conn.close()


def test_a_verdict_on_one_connection_is_never_applied_to_the_next(mail):
    # The first Muninn is slow to say who it is; a second, over-privileged one
    # connects meanwhile. Whatever the order, mail must end up refused.
    release = threading.Event()

    class SlowMuninn(FakeMuninn):
        def _loop(self):
            release.wait(5)
            super()._loop()

    SlowMuninn()
    second = threading.Thread(
        target=FakeMuninn, kwargs={"permissions": ["messagesRead", "compose.send"]}, daemon=True
    )
    second.start()
    release.set()
    second.join(5)
    assert wait_for(lambda: "compose.send" in mail.health().get("reason", ""))
    assert mail.health()["available"] is False


def test_no_request_travels_on_a_connection_that_is_still_being_checked(mail):
    release = threading.Event()

    class SlowMuninn(FakeMuninn):
        def _loop(self):
            release.wait(5)
            super()._loop()

    slow = SlowMuninn(answers={"accounts.list": {"accounts": []}})
    assert wait_for(lambda: mail._link.connected)
    # Whatever the adapter believed about an earlier connection, the link itself refuses.
    mail._available = True
    with pytest.raises(HuginnError) as caught:
        mail.call("accounts.list", {})
    assert caught.value.code == "adapter_unavailable"
    release.set()
    assert wait_for(lambda: mail._muninn is not None)
    assert mail.call("accounts.list", {}) == {"accounts": []}
    assert [request["op"] for request in slow.seen] == ["info", "accounts.list"]


def test_a_change_with_bad_controls_is_refused_and_recorded(tmp_path):
    core = Core("read-token", "write-token", JsonLines(tmp_path / "audit.jsonl"))
    core.add(Recorder())
    for role, params, code in (
        ("write-token", {"dry_run": "yes"}, "bad_request"),
        ("write-token", {"idempotency_key": ""}, "bad_request"),
        ("read-token", {"dry_run": "yes"}, "denied"),
    ):
        with pytest.raises(HuginnError) as caught:
            core.call(core.role_for(role), "recorder", "thing.change", params)
        assert caught.value.code == code
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    results = [json.loads(line)["result"] for line in lines]
    assert results == ["bad_request", "bad_request", "denied"]


def test_a_keyed_change_is_not_repeated_after_the_audit_log_failed(tmp_path, monkeypatch):
    audit = JsonLines(tmp_path / "audit.jsonl")
    core = Core("read-token", "write-token", audit, tmp_path / "idempotency.json")
    recorder = Recorder()
    core.add(recorder)
    real_append = audit.append

    def full_disk(entry):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(audit, "append", full_disk)
    with pytest.raises(OSError):
        core.call("write", "recorder", "thing.change", {"idempotency_key": "job-1"})
    monkeypatch.setattr(audit, "append", real_append)
    assert core.call("write", "recorder", "thing.change", {"idempotency_key": "job-1"}) == {"n": 1}
    assert recorder.changes == 1


class Recorder:
    name = "recorder"
    ops = {"thing.change": "write"}

    def __init__(self):
        self.changes = 0

    def health(self):
        return {"available": True}

    def describe(self, op, params):
        return {"ids": [], "target": None}

    def change(self, op, params, dry_run):
        self.changes += 1
        return {"n": self.changes}


@pytest.fixture
def port(tmp_path):
    core = Core("read-token", "write-token", JsonLines(tmp_path / "audit.jsonl"))
    server = make_server(core, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def test_a_negative_content_length_is_rejected_without_reading(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.putrequest("POST", "/v1/mail/messages/search")
    connection.putheader("Authorization", "Bearer read-token")
    connection.putheader("Content-Length", "-1")
    connection.endheaders()
    response = connection.getresponse()
    assert response.status == 400
    assert json.loads(response.read())["error"]["code"] == "bad_request"
    connection.close()


def test_a_refused_request_does_not_leave_its_body_for_the_next_one(port):
    raw = socket.create_connection(("127.0.0.1", port), timeout=5)
    bad = b"POST /v1/x/y HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n\r\n{}"
    good = b"GET /v1/health HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer read-token\r\n\r\n"
    raw.sendall(bad + good)
    answer = b""
    while chunk := raw.recv(4096):
        answer += chunk
    raw.close()
    assert answer.startswith(b"HTTP/1.1 401")
    assert b"Connection: close" in answer
    assert answer.count(b"HTTP/1.1 ") == 1, "the leftover body was not parsed as a request"
    assert json.loads(answer.split(b"\r\n\r\n", 1)[1])["error"]["code"] == "unauthenticated"
