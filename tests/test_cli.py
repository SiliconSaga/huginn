from huginn import cli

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


def test_a_refusal_with_the_write_token_gets_no_hint(monkeypatch, capsys):
    code, seen = run(monkeypatch, ["call", "tasks", "tasks.create", "--write"], (403, DENIED))
    assert code == 1
    assert seen["write"] is True
    assert capsys.readouterr().err == ""
