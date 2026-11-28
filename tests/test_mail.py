from multiprocessing import AuthenticationError

import pytest
from conftest import FakeMuninn, wait_for

from huginn.errors import HuginnError


def available(adapter):
    return adapter.health()["available"]


def test_unavailable_until_muninn_connects(mail):
    assert not available(mail)
    with pytest.raises(HuginnError) as caught:
        mail.call("accounts.list", {})
    assert caught.value.code == "adapter_unavailable"


def test_passes_operations_through_unchanged(mail):
    accounts = [{"id": "account1", "name": "Test", "type": "imap"}]
    muninn = FakeMuninn({"accounts.list": accounts})
    assert wait_for(lambda: available(mail))
    assert mail.call("accounts.list", {"x": 1}) == accounts
    assert muninn.seen[-1]["op"] == "accounts.list"
    assert muninn.seen[-1]["params"] == {"x": 1}


def test_refuses_a_muninn_that_can_send(mail):
    FakeMuninn(permissions=["accountsRead", "messagesRead", "nativeMessaging", "compose.send"])
    assert wait_for(lambda: "reason" in mail.health() and "compose.send" in mail.health()["reason"])
    assert not available(mail)
    with pytest.raises(HuginnError) as caught:
        mail.call("accounts.list", {})
    assert caught.value.code == "adapter_unavailable"


def test_refuses_a_muninn_that_can_delete(mail):
    FakeMuninn(permissions=["messagesRead", "messagesDelete"])
    assert wait_for(lambda: "messagesDelete" in mail.health().get("reason", ""))
    assert not available(mail)


def test_wrong_relay_secret_is_turned_away(mail):
    with pytest.raises((AuthenticationError, EOFError, OSError)):
        FakeMuninn(secret=b"not the secret")
    assert not available(mail)


def test_muninn_errors_keep_their_code(mail):
    FakeMuninn({"messages.get": {"error": {"code": "ambiguous", "message": "two copies"}}})
    assert wait_for(lambda: available(mail))
    with pytest.raises(HuginnError) as caught:
        mail.call("messages.get", {})
    assert caught.value.code == "ambiguous"


def test_unknown_error_codes_become_source_error(mail):
    FakeMuninn({"messages.get": {"error": {"code": "whatever", "message": "odd"}}})
    assert wait_for(lambda: available(mail))
    with pytest.raises(HuginnError) as caught:
        mail.call("messages.get", {})
    assert caught.value.code == "source_error"


def test_each_connection_leaves_a_gap_marker_then_arrivals_are_numbered(mail):
    muninn = FakeMuninn()
    assert wait_for(lambda: available(mail))
    muninn.arrive(
        {"account": "account1", "folder": "/INBOX", "message_id": "<a@x>", "subject": "one"},
        {"account": "account1", "folder": "/INBOX", "subject": "no id"},
    )
    assert wait_for(lambda: mail.health()["last_arrival_number"] == 3)
    listing = mail.call("arrivals.list", {"after": 0})
    kinds = [entry["kind"] for entry in listing["entries"]]
    assert kinds == ["gap", "arrival", "arrival"]
    assert listing["entries"][1]["message_id"] == "<a@x>"
    assert listing["entries"][2]["no_message_id"] is True
    assert "message_id" not in listing["entries"][2]
    assert listing["last_number"] == 3 and listing["more"] is False

    muninn.close()
    assert wait_for(lambda: not available(mail))
    FakeMuninn()
    assert wait_for(lambda: available(mail))
    later = mail.call("arrivals.list", {"after": 3})
    assert [entry["kind"] for entry in later["entries"]] == ["gap"]
    assert later["entries"][0]["down_since"]


def test_arrivals_can_be_read_while_thunderbird_is_closed(mail):
    assert mail.call("arrivals.list", {}) == {"entries": [], "last_number": 0, "more": False}


def test_arrivals_paging(mail):
    muninn = FakeMuninn()
    assert wait_for(lambda: available(mail))
    muninn.arrive(*[{"account": "a", "message_id": f"<{i}@x>"} for i in range(5)])
    assert wait_for(lambda: mail.health()["last_arrival_number"] == 6)
    page = mail.call("arrivals.list", {"after": 1, "limit": 2})
    assert [entry["n"] for entry in page["entries"]] == [2, 3]
    assert page["last_number"] == 3 and page["more"] is True


def test_arrivals_rejects_bad_numbers(mail):
    with pytest.raises(HuginnError) as caught:
        mail.call("arrivals.list", {"after": "soon"})
    assert caught.value.code == "bad_request"
