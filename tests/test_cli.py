import urllib.error

import pytest

from huginn import cli, state
from huginn.google import CLIENT_FILE
from huginn.journal import JsonLines

DENIED = {"error": {"code": "denied", "message": "needs the write token"}}


def run(monkeypatch, argv, answer):
    seen = {}

    def request(method, path, body, *, write, port):
        seen.update(path=path, body=body, write=write)
        return answer

    monkeypatch.setattr(cli, "request", request)
    return cli.main(argv), seen


def test_a_refused_change_says_how_to_send_the_write_token(monkeypatch, capsys):
    code, seen = run(monkeypatch, ["call", "tasks", "tasks.create", "title=x"], (403, DENIED))
    assert code == 1
    assert seen == {"path": "/v1/tasks/tasks/create", "body": {"title": "x"}, "write": False}
    assert "--write" in capsys.readouterr().err


def test_write_may_stand_before_between_or_after_the_parameters(monkeypatch):
    for argv in (
        ["call", "tasks", "tasks.create", "--write", "list=a", "title=x"],
        ["call", "tasks", "tasks.create", "list=a", "--write", "title=x"],
        ["call", "tasks", "tasks.create", "list=a", "title=x", "--write"],
    ):
        code, seen = run(monkeypatch, argv, (200, {}))
        assert code == 0
        assert seen["body"] == {"list": "a", "title": "x"}
        assert seen["write"] is True


def test_an_unknown_option_is_still_an_error(monkeypatch):
    with pytest.raises(SystemExit):
        run(monkeypatch, ["call", "tasks", "tasks.create", "--wirte", "title=x"], (200, {}))
    with pytest.raises(SystemExit):
        run(monkeypatch, ["health", "stray"], (200, {}))


def test_a_wrong_client_file_leaves_the_working_client_alone(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HUGINN_HOME", str(tmp_path / "state"))
    good = '{"installed": {"client_id": "id", "auth_uri": "a", "token_uri": "t"}}'
    state.write_private(CLIENT_FILE, good)
    wrong = tmp_path / "wrong.json"
    number = '{"installed": {"client_id": 7, "auth_uri": "a", "token_uri": "t"}}'
    for text in ("{}", "[]", '{"installed": {"client_id": ""}}', number, "not json"):
        wrong.write_text(text)
        assert cli.main(["auth", "google", "--client", str(wrong)]) == 1
        assert "cannot read the client file" in capsys.readouterr().err
        assert (state.state_dir() / CLIENT_FILE).read_text() == good


def audit_home(tmp_path, monkeypatch, entries):
    monkeypatch.setenv("HUGINN_HOME", str(tmp_path / "state"))
    log = JsonLines(state.ensure_state_dir() / "audit.jsonl")
    for entry in entries:
        log.append(entry)


MOVED = {"adapter": "tasks", "op": "tasks.move", "ids": ["T1"], "target": "L1", "to": "L2"}


def test_audit_shows_names_where_the_service_can_give_them(tmp_path, monkeypatch, capsys):
    audit_home(
        tmp_path,
        monkeypatch,
        [
            {**MOVED, "result": "ok"},
            {"adapter": "tasks", "op": "tasks.create", "ids": [], "target": "L9", "result": "no"},
            {"adapter": "mail", "op": "x", "ids": ["<a@b>"], "target": "L1", "result": "denied"},
        ],
    )
    asked = []

    def request(method, path, body, *, write, port):
        asked.append((path, body, write))
        if path.endswith("lists/list"):
            lists = [{"id": "L1", "title": "Inbox"}, {"id": "L2", "title": "Sorted"}]
            return 200, {"lists": lists}
        if body == {"list": "L2", "task": "T1"}:
            return 200, {"task": {"title": "Call the dentist"}}
        return 404, {"error": {"code": "not_found"}}

    monkeypatch.setattr(cli, "request", request)
    assert cli.main(["audit"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["when", "result", "op", "what", "where"]
    assert "ok" in lines[2] and "Call the dentist" in lines[2] and "Inbox -> Sorted" in lines[2]
    assert lines[3].rstrip().endswith("L9")
    assert "<a@b>" in lines[4] and lines[4].rstrip().endswith("L1")
    assert all(write is False for _, _, write in asked)
    # The moved task is looked up where it now is, and mail ids are not looked up at all.
    assert [body for path, body, _ in asked if path.endswith("tasks/get")] == [
        {"list": "L2", "task": "T1"}
    ]


def test_audit_works_with_the_service_down_and_keeps_to_the_last_lines(
    tmp_path, monkeypatch, capsys
):
    audit_home(tmp_path, monkeypatch, [{**MOVED, "result": "denied"}, {**MOVED, "result": "ok"}])

    def request(*args, **kwargs):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(cli, "request", request)
    assert cli.main(["audit", "--last", "1"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3 and "ok" in lines[2] and "T1" in lines[2] and "L1 -> L2" in lines[2]


def test_audit_survives_damaged_lines_and_shows_control_characters_as_text(
    tmp_path, monkeypatch, capsys
):
    audit_home(
        tmp_path,
        monkeypatch,
        [
            {"adapter": "tasks", "op": 3, "ids": 7, "target": ["L1"], "to": {}, "result": None},
            {**MOVED, "to": "L2\n2026-01-01  ok  forged\x1b[2J", "result": "not_found"},
            {**MOVED, "ids": ["T1", 5, None], "result": "ok"},
        ],
    )
    assert cli.main(["audit", "--ids"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 5
    assert "\\n2026-01-01  ok  forged\\x1b[2J" in lines[3]
    assert "T1" in lines[4] and "L1 -> L2" in lines[4]


def test_audit_refuses_to_show_no_lines(tmp_path, monkeypatch):
    audit_home(tmp_path, monkeypatch, [{**MOVED, "result": "ok"}])
    for count in ("0", "-3", "many"):
        with pytest.raises(SystemExit):
            cli.main(["audit", "--ids", "--last", count])


def test_audit_of_an_empty_log_says_so(tmp_path, monkeypatch, capsys):
    audit_home(tmp_path, monkeypatch, [])
    assert cli.main(["audit", "--ids"]) == 0
    assert "empty" in capsys.readouterr().out


def test_a_refusal_with_the_write_token_gets_no_hint(monkeypatch, capsys):
    code, seen = run(monkeypatch, ["call", "tasks", "tasks.create", "--write"], (403, DENIED))
    assert code == 1
    assert seen["write"] is True
    assert capsys.readouterr().err == ""
