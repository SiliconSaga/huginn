import http.client
import json
import threading

import pytest

from huginn.core import Core
from huginn.errors import HuginnError
from huginn.journal import JsonLines
from huginn.server import make_server


class EchoAdapter:
    name = "echo"
    ops = {"things.read": "read", "things.change": "write", "things.break": "read"}

    def health(self):
        return {"available": True}

    def call(self, op, params):
        if op == "things.break":
            raise HuginnError("ambiguous", "two of them")
        return {"op": op, "params": params}

    def describe(self, op, params):
        return {"ids": [], "target": None}

    def change(self, op, params, dry_run):
        return {"op": op, "params": params}


@pytest.fixture
def service(tmp_path):
    core = Core("read-token", "write-token", JsonLines(tmp_path / "audit.jsonl"))
    core.add(EchoAdapter())
    server = make_server(core, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], tmp_path
    server.shutdown()
    server.server_close()


def call(port, method, path, body=None, token="read-token", host=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if host:
        headers["Host"] = host
    data = None if body is None else json.dumps(body)
    connection.request(method, path, body=data, headers=headers)
    response = connection.getresponse()
    payload = json.loads(response.read())
    connection.close()
    return response.status, payload


def test_health_lists_adapters(service):
    port, _ = service
    status, payload = call(port, "GET", "/v1/health")
    assert status == 200
    assert payload["adapters"] == {"echo": {"available": True}}


@pytest.mark.parametrize("token", [None, "wrong", ""])
def test_a_missing_or_wrong_token_is_refused(service, token):
    port, _ = service
    status, payload = call(port, "GET", "/v1/health", token=token)
    assert status == 401
    assert payload["error"]["code"] == "unauthenticated"


def test_slashes_in_the_path_become_dots_in_the_operation(service):
    port, _ = service
    status, payload = call(port, "POST", "/v1/echo/things/read", {"a": 1})
    assert (status, payload) == (200, {"op": "things.read", "params": {"a": 1}})


def test_the_read_token_cannot_change_things_and_the_refusal_is_audited(service):
    port, home = service
    status, payload = call(port, "POST", "/v1/echo/things/change", {})
    assert status == 403 and payload["error"]["code"] == "denied"
    line = json.loads((home / "audit.jsonl").read_text().splitlines()[0])
    assert line["result"] == "denied" and line["op"] == "things.change" and line["token"] == "read"


def test_the_write_token_can_change_things(service):
    port, _ = service
    status, _ = call(port, "POST", "/v1/echo/things/change", {}, token="write-token")
    assert status == 200


def test_adapter_errors_carry_their_code_and_status(service):
    port, _ = service
    status, payload = call(port, "POST", "/v1/echo/things/break", {})
    assert status == 409 and payload["error"] == {"code": "ambiguous", "message": "two of them"}


@pytest.mark.parametrize("path", ["/v1/nope/things/read", "/v1/echo/things/nope", "/v1/echo", "/"])
def test_unknown_adapters_operations_and_paths_are_not_found(service, path):
    port, _ = service
    status, payload = call(port, "POST", path, {})
    assert status == 404 and payload["error"]["code"] == "not_found"


def test_a_body_that_is_not_a_json_object_is_rejected(service):
    port, _ = service
    status, payload = call(port, "POST", "/v1/echo/things/read", [1, 2])
    assert status == 400 and payload["error"]["code"] == "bad_request"


def test_a_request_addressed_to_another_name_is_refused(service):
    port, _ = service
    status, payload = call(port, "GET", "/v1/health", host="evil.example")
    assert status == 403 and payload["error"]["code"] == "denied"
