"""The relay as Thunderbird runs it: a child process speaking native messaging on its pipes."""

import io
import json
import os
import struct
import subprocess
import sys
import threading

from conftest import wait_for

from huginn import relay, state
from huginn.link import MuninnLink


def frame(message: dict) -> bytes:
    body = json.dumps(message).encode("utf-8")
    return struct.pack("@I", len(body)) + body


def start_relay():
    return subprocess.Popen(
        [sys.executable, "-m", "huginn.relay"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=os.environ.copy(),
    )


def test_frames_round_trip():
    stream = io.BytesIO()
    relay.write_frame(stream, b'{"a": 1}')
    stream.seek(0)
    assert relay.read_frame(stream) == b'{"a": 1}'
    assert relay.read_frame(stream) is None


def test_a_cut_off_frame_reads_as_the_end():
    assert relay.read_frame(io.BytesIO(struct.pack("@I", 50) + b"short")) is None


def test_relay_exits_at_once_when_huginn_is_not_running(home):
    process = start_relay()
    assert process.wait(timeout=20) == relay.EXIT_NO_HUGINN


def test_relay_carries_requests_answers_and_events(home):
    events = []
    secret = state.read_secret(state.RELAY_SECRET).encode("ascii")
    link = MuninnLink(state.relay_address(), state.relay_family(), secret, on_event=events.append)
    link.start()
    process = start_relay()
    try:
        assert wait_for(lambda: link.connected, timeout=20)

        answer = {}
        caller = threading.Thread(
            target=lambda: answer.update(result=link.request("info", {"q": "é"}, timeout=10))
        )
        caller.start()

        # What Thunderbird would hand to Muninn.
        request = json.loads(relay.read_frame(process.stdout))
        assert request["op"] == "info" and request["params"] == {"q": "é"}

        # What Muninn would send back, then something unprompted.
        process.stdin.write(frame({"id": request["id"], "result": {"version": "0.1.0"}}))
        process.stdin.write(frame({"event": "mail.arrived", "messages": []}))
        process.stdin.flush()

        caller.join(timeout=10)
        assert answer["result"] == {"version": "0.1.0"}
        assert wait_for(lambda: events == [{"event": "mail.arrived", "messages": []}])

        # Thunderbird closing the port ends the relay, and Huginn notices.
        process.stdin.close()
        assert process.wait(timeout=10) == 0
        assert wait_for(lambda: not link.connected)
    finally:
        process.kill()
        link.stop()
