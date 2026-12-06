import json
import socket
import time
import urllib.parse
import urllib.request

import pytest
from fake_google import FakeGoogle

from huginn import state
from huginn.adapters.tasks import TasksAdapter
from huginn.core import Core
from huginn.errors import HuginnError
from huginn.google import CLIENT_FILE, TOKEN_FILE, GoogleAuth
from huginn.journal import JsonLines


@pytest.fixture
def google(home):
    fake = FakeGoogle()
    state.write_private(CLIENT_FILE, fake.client_file())
    yield fake
    fake.close()


def sign_in_stored(expired=False):
    """Put a sign-in on disk as `huginn auth google` would have left it."""
    token = {
        "refresh_token": "refresh-1",
        "access_token": "stale",
        "expires_at": 0 if expired else time.time() + 3600,
        "signed_in_at": time.time() - 2 * 86400,
    }
    state.write_private(TOKEN_FILE, json.dumps(token))


@pytest.fixture
def tasks(google, home):
    sign_in_stored(expired=True)
    return TasksAdapter(GoogleAuth(home), ["Agent test"], google.url + "/tasks/v1")


@pytest.fixture
def core(tasks, home):
    core = Core("read", "write", JsonLines(home / "audit.jsonl"), home / "idempotency.json")
    core.add(tasks)
    return core


def audit_lines(home):
    return [json.loads(line) for line in (home / "audit.jsonl").read_text().splitlines()]


# -- reading ---------------------------------------------------------------


def test_lists_say_which_are_writable(tasks):
    assert tasks.call("lists.list", {})["lists"] == [
        {"id": "L1", "title": "Agent test", "updated": None, "writable": True},
        {"id": "L2", "title": "My Tasks", "updated": None, "writable": False},
    ]


def test_listing_shapes_tasks_and_hides_completed_by_default(tasks, google):
    google.add_task("L2", title="Call the dentist", due="2026-12-15T00:00:00.000Z", notes="am")
    google.add_task("L2", title="Done already", status="completed")
    listed = tasks.call("tasks.list", {"list": "L2"})["tasks"]
    assert [task["title"] for task in listed] == ["Call the dentist"]
    assert listed[0]["due"] == "2026-12-15" and listed[0]["status"] == "open"
    assert listed[0]["list"] == "L2" and listed[0]["notes"] == "am"
    everything = tasks.call("tasks.list", {"list": "L2", "status": "all"})["tasks"]
    assert len(everything) == 2
    done = tasks.call("tasks.list", {"list": "L2", "status": "completed"})["tasks"]
    assert [task["title"] for task in done] == ["Done already"]


def test_updated_since_reports_only_later_changes(tasks, google):
    google.add_task("L2", title="old")
    newer = google.add_task("L2", title="new")
    listed = tasks.call("tasks.list", {"list": "L2", "updated_since": newer["updated"]})
    assert [task["title"] for task in listed["tasks"]] == ["new"]


def test_updated_since_is_sent_to_google_in_utc(tasks, google):
    tasks.call("tasks.list", {"list": "L2", "updated_since": "2026-11-28T10:00:00+01:00"})
    assert google.queries[-1]["updatedMin"] == "2026-11-28T09:00:00Z"


def test_a_renamed_list_stops_being_writable_at_once(core, google):
    core.call("write", "tasks", "tasks.create", {"list": "L1", "title": "while named"})
    google.lists["L1"] = "Renamed"
    with pytest.raises(HuginnError) as caught:
        core.call("write", "tasks", "tasks.create", {"list": "L1", "title": "after the rename"})
    assert caught.value.code == "denied"
    assert len(google.tasks["L1"]) == 1


def test_the_sign_in_is_saved_where_it_is_read_from(google, home, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / CLIENT_FILE).write_text(google.client_file())
    (elsewhere / TOKEN_FILE).write_text(
        json.dumps({"refresh_token": "refresh-1", "access_token": "stale", "expires_at": 0})
    )
    auth = GoogleAuth(elsewhere)
    assert auth.access_token() in google.access_tokens
    assert json.loads((elsewhere / TOKEN_FILE).read_text())["access_token"] != "stale"
    assert not (home / TOKEN_FILE).exists()


def test_bad_parameters_are_rejected_before_google_is_called(tasks, google):
    for params in (
        {},
        {"list": "L2", "status": "pending"},
        {"list": "L2", "limit": 0},
        {"list": "L2", "updated_since": "yesterday"},
        {"list": "L2", "updated_since": "2026-11-28"},
        {"list": "L2", "updated_since": "2026-11-28T09:00:00"},
    ):
        with pytest.raises(HuginnError) as caught:
            tasks.call("tasks.list", params)
        assert caught.value.code == "bad_request"
    assert google.requests == []


def test_a_missing_task_is_not_found(tasks):
    with pytest.raises(HuginnError) as caught:
        tasks.call("tasks.get", {"list": "L1", "task": "nope"})
    assert caught.value.code == "not_found"


# -- changing --------------------------------------------------------------


def test_create_update_complete_and_reopen(core, google, home):
    created = core.call(
        "write", "tasks", "tasks.create", {"list": "L1", "title": "Buy blinds", "due": "2026-12-01"}
    )["task"]
    assert created["title"] == "Buy blinds" and created["due"] == "2026-12-01"
    assert audit_lines(home)[-1]["ids"] == [created["id"]]
    task = {"list": "L1", "task": created["id"]}

    updated = core.call("write", "tasks", "tasks.update", {**task, "notes": "bedroom", "due": None})
    assert updated["task"]["notes"] == "bedroom" and updated["task"]["due"] is None

    done = core.call("write", "tasks", "tasks.complete", task)["task"]
    assert done["status"] == "completed" and done["completed_at"]
    reopened = core.call("write", "tasks", "tasks.complete", {**task, "completed": False})["task"]
    assert reopened["status"] == "open"

    lines = audit_lines(home)
    assert [line["op"] for line in lines] == [
        "tasks.create",
        "tasks.update",
        "tasks.complete",
        "tasks.complete",
    ]
    assert all(line["result"] == "ok" and line["target"] == "L1" for line in lines)
    assert lines[1]["ids"] == [created["id"]]
    assert "Buy blinds" not in (home / "audit.jsonl").read_text()


def test_a_list_not_named_in_the_configuration_cannot_be_changed(core, google, home):
    existing = google.add_task("L2", title="Mine")
    for op, params in (
        ("tasks.create", {"list": "L2", "title": "x"}),
        ("tasks.update", {"list": "L2", "task": existing["id"], "title": "x"}),
        ("tasks.complete", {"list": "L2", "task": existing["id"]}),
    ):
        with pytest.raises(HuginnError) as caught:
            core.call("write", "tasks", op, params)
        assert caught.value.code == "denied"
    assert google.tasks["L2"][existing["id"]]["title"] == "Mine"
    assert [line["result"] for line in audit_lines(home)] == ["denied"] * 3
    assert not any(method in ("POST", "PATCH") for method, _, _ in google.requests)


def test_the_read_token_cannot_change_tasks(core, google):
    with pytest.raises(HuginnError) as caught:
        core.call("read", "tasks", "tasks.create", {"list": "L1", "title": "x"})
    assert caught.value.code == "denied"
    assert google.requests == []


def test_dry_run_says_what_would_happen_and_changes_nothing(core, google, home):
    answer = core.call(
        "write", "tasks", "tasks.create", {"list": "L1", "title": "Maybe", "dry_run": True}
    )
    assert answer == {
        "dry_run": True,
        "would": {"op": "tasks.create", "list": "L1", "set": {"title": "Maybe"}},
    }
    assert google.tasks["L1"] == {}
    assert audit_lines(home)[0]["result"] == "dry_run"


def test_dry_run_of_a_subtask_names_its_parent(core, google):
    params = {"list": "L1", "title": "Measure", "parent": "T9", "dry_run": True}
    would = core.call("write", "tasks", "tasks.create", params)["would"]
    assert would["parent"] == "T9"
    assert google.tasks["L1"] == {}


def test_dry_run_still_applies_the_access_rules(core):
    with pytest.raises(HuginnError) as caught:
        core.call("write", "tasks", "tasks.create", {"list": "L2", "title": "x", "dry_run": True})
    assert caught.value.code == "denied"


def test_a_repeat_with_the_same_key_does_nothing_more(core, google, home):
    params = {"list": "L1", "title": "Once", "idempotency_key": "job-42"}
    first = core.call("write", "tasks", "tasks.create", params)
    second = core.call("write", "tasks", "tasks.create", params)
    assert first == second
    assert len(google.tasks["L1"]) == 1
    assert [line["result"] for line in audit_lines(home)] == ["ok", "repeat"]

    # The memory of it survives a restart.
    restarted = Core("read", "write", JsonLines(home / "audit.jsonl"), home / "idempotency.json")
    restarted.add(core._adapters["tasks"])
    assert restarted.call("write", "tasks", "tasks.create", params) == first
    assert len(google.tasks["L1"]) == 1


def test_the_audit_line_for_a_create_names_the_task_made_not_one_sent_along(core, home):
    params = {"list": "L1", "title": "x", "task": "OLD"}
    made = core.call("write", "tasks", "tasks.create", params)["task"]
    assert audit_lines(home)[-1]["ids"] == [made["id"]]
    core.call("write", "tasks", "tasks.create", {**params, "dry_run": True})
    assert audit_lines(home)[-1]["ids"] == []


def test_a_task_moves_between_two_writable_lists(core, tasks, google, home):
    google.lists["L3"] = "Sorted"
    google.tasks["L3"] = {}
    tasks._write_lists.add("Sorted")
    task = google.add_task("L1", title="Call the dentist", due="2026-12-15T00:00:00.000Z")
    move = {"list": "L1", "task": task["id"], "to": "L3"}

    would = core.call("write", "tasks", "tasks.move", {**move, "dry_run": True})
    assert would == {"dry_run": True, "would": {"op": "tasks.move", **move}}
    assert task["id"] in google.tasks["L1"]

    moved = core.call("write", "tasks", "tasks.move", move)["task"]
    assert moved["list"] == "L3" and moved["title"] == "Call the dentist"
    assert moved["due"] == "2026-12-15"
    assert google.tasks["L1"] == {} and task["id"] in google.tasks["L3"]
    last = audit_lines(home)[-1]
    assert (last["op"], last["target"], last["to"], last["ids"], last["result"]) == (
        "tasks.move",
        "L1",
        "L3",
        [task["id"]],
        "ok",
    )


def test_a_sub_task_is_not_moved_away_from_its_parent(core, tasks, google):
    google.lists["L3"] = "Sorted"
    google.tasks["L3"] = {}
    tasks._write_lists.add("Sorted")
    parent = google.add_task("L1", title="parent")
    child = google.add_task("L1", title="child", parent=parent["id"])
    for extra in ({}, {"dry_run": True}):
        with pytest.raises(HuginnError) as caught:
            move = {"list": "L1", "task": child["id"], "to": "L3", **extra}
            core.call("write", "tasks", "tasks.move", move)
        assert caught.value.code == "bad_request"
    assert child["id"] in google.tasks["L1"]


def test_a_move_needs_both_lists_to_be_writable(core, google, home):
    mine = google.add_task("L2", title="mine")
    agents = google.add_task("L1", title="the agent's")
    for move, code in (
        ({"list": "L2", "task": mine["id"], "to": "L1"}, "denied"),
        ({"list": "L1", "task": agents["id"], "to": "L2"}, "denied"),
        ({"list": "L1", "task": agents["id"], "to": "nowhere"}, "not_found"),
        ({"list": "L1", "task": agents["id"], "to": "L1"}, "bad_request"),
        ({"list": "L1", "task": agents["id"]}, "bad_request"),
    ):
        with pytest.raises(HuginnError) as caught:
            core.call("write", "tasks", "tasks.move", move)
        assert caught.value.code == code
        assert audit_lines(home)[-1]["result"] == code
    assert mine["id"] in google.tasks["L2"] and agents["id"] in google.tasks["L1"]
    assert not [request for request in google.requests if request[0] == "POST"]


def test_update_needs_something_to_change_and_a_real_date(core):
    for extra in ({}, {"due": "next week"}, {"title": ""}):
        with pytest.raises(HuginnError) as caught:
            core.call("write", "tasks", "tasks.update", {"list": "L1", "task": "T1", **extra})
        assert caught.value.code == "bad_request"


def test_there_is_no_way_to_delete(tasks, core, google):
    assert not any("delete" in op or "remove" in op or "clear" in op for op in tasks.ops)
    for op in ("tasks.delete", "lists.delete", "tasks.clear"):
        with pytest.raises(HuginnError) as caught:
            core.call("write", "tasks", op, {"list": "L1", "task": "T1"})
        assert caught.value.code == "not_found"
    assert not any(method == "DELETE" for method, _, _ in google.requests)


# -- sign-in ---------------------------------------------------------------


def test_an_expired_access_token_is_renewed_and_never_reported(tasks, google, home):
    tasks.call("lists.list", {})
    stored = json.loads((home / TOKEN_FILE).read_text())
    assert stored["access_token"] in google.access_tokens
    health = tasks.health()
    assert health["available"] is True and health["signed_in"] is True
    assert 4.9 <= health["days_left_if_testing_client"] <= 5.1
    assert "access" not in json.dumps(health) and "refresh" not in json.dumps(health)


def test_a_token_google_rejects_early_is_renewed_once(google, home):
    sign_in_stored(expired=False)  # looks fresh, but Google does not know it
    adapter = TasksAdapter(GoogleAuth(home), [], google.url + "/tasks/v1")
    assert len(adapter.call("lists.list", {})["lists"]) == 2


def test_a_withdrawn_sign_in_makes_the_adapter_unavailable_with_advice(tasks, google):
    google.refresh_tokens.clear()
    with pytest.raises(HuginnError) as caught:
        tasks.call("lists.list", {})
    assert caught.value.code == "adapter_unavailable"
    assert "huginn auth google" in caught.value.message


def test_an_odd_answer_from_google_is_reported_not_crashed_on(tasks, google):
    for odd in (
        {"access_token": "a", "expires_in": None},
        {"access_token": "a", "expires_in": "soon"},
        {"access_token": 7, "expires_in": 3600},
        {"access_token": "a", "expires_in": 3600, "scope": ["tasks"]},
    ):
        google.token_answer = odd
        with pytest.raises(HuginnError) as caught:
            tasks.call("lists.list", {})
        assert caught.value.code == "source_error"


def test_a_renewal_does_not_overwrite_a_sign_in_made_meanwhile(tasks, google, home):
    newer = {"refresh_token": "refresh-2", "access_token": "newer", "expires_at": time.time() + 900}

    def sign_in_elsewhere():
        # What `huginn auth google`, run in another terminal, does while Google answers.
        google.refresh_tokens.add("refresh-2")
        state.write_private(TOKEN_FILE, json.dumps(newer))

    google.before_token_answer = sign_in_elsewhere
    assert GoogleAuth(home).access_token() == "newer"
    assert json.loads((home / TOKEN_FILE).read_text()) == newer


def test_a_silent_connection_does_not_hold_up_the_sign_in(google, home):
    approve = browser_that_approves(google)

    def open_browser(url):
        port = urllib.parse.urlparse(
            dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))["redirect_uri"]
        ).port
        silent = socket.create_connection(("127.0.0.1", port), timeout=5)
        silent.sendall(b"G")  # the start of a request that never continues
        held.append(silent)
        approve(url)

    held = []
    auth = GoogleAuth(home)
    try:
        auth.sign_in(open_browser=open_browser, timeout=4)
    finally:
        for connection in held:
            connection.close()
    assert auth.status()["signed_in"] is True


def test_health_explains_what_is_missing(home):
    adapter = TasksAdapter(GoogleAuth(home), [])
    assert "no Google client" in adapter.health()["reason"]
    state.write_private(CLIENT_FILE, FakeGoogle.client_file(type("U", (), {"url": "http://x"})))
    assert "not signed in" in adapter.health()["reason"]
    assert adapter.health()["available"] is False


def browser_that_approves(google, tamper_state=False):
    """Plays the user's browser: reads Google's consent address and follows the redirect."""

    def open_browser(url):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        assert query["scope"] == "https://www.googleapis.com/auth/tasks"
        assert query["code_challenge_method"] == "S256"
        assert query["redirect_uri"].startswith("http://127.0.0.1:")
        google.codes["code-1"] = query["code_challenge"]
        state_value = "forged" if tamper_state else query["state"]
        back = f"{query['redirect_uri']}/?code=code-1&state={state_value}"

        def follow():
            try:
                urllib.request.urlopen(back, timeout=5).read()
            except OSError:
                pass

        import threading

        threading.Thread(target=follow, daemon=True).start()

    return open_browser


def test_browser_sign_in_stores_a_token_that_works(google, home):
    auth = GoogleAuth(home)
    auth.sign_in(open_browser=browser_that_approves(google), timeout=10)
    assert auth.status()["signed_in"] is True
    adapter = TasksAdapter(auth, [], google.url + "/tasks/v1")
    assert len(adapter.call("lists.list", {})["lists"]) == 2


def test_sign_in_ignores_a_redirect_with_the_wrong_state(google, home):
    auth = GoogleAuth(home)
    with pytest.raises(HuginnError) as caught:
        auth.sign_in(open_browser=browser_that_approves(google, tamper_state=True), timeout=2)
    assert caught.value.code == "timeout"
    assert auth.status() == {"signed_in": False}


def test_sign_in_refuses_a_wider_permission_than_it_asked_for(google, home):
    google.granted_scope = "https://www.googleapis.com/auth/tasks https://mail.google.com/"
    auth = GoogleAuth(home)
    with pytest.raises(HuginnError) as caught:
        auth.sign_in(open_browser=browser_that_approves(google), timeout=10)
    assert caught.value.code == "denied"
    assert auth.status() == {"signed_in": False}
