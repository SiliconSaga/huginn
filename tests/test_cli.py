import pytest

from huginn import cli, state
from huginn.google import CLIENT_FILE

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


def test_a_refusal_with_the_write_token_gets_no_hint(monkeypatch, capsys):
    code, seen = run(monkeypatch, ["call", "tasks", "tasks.create", "--write"], (403, DENIED))
    assert code == 1
    assert seen["write"] is True
    assert capsys.readouterr().err == ""
