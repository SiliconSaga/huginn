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

from huginn import state
from huginn.core import Core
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
    FakeMuninn()
    assert wait_for(lambda: mail.health()["available"], timeout=3)
    for conn in silent:
        conn.close()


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
