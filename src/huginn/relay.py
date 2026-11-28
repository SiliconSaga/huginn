"""The relay: the program Thunderbird starts when Muninn opens its native-messaging port.

It connects to the running Huginn and copies messages both ways. It holds no
logic and never looks inside a message. If Huginn is not running it exits at
once, and Muninn tries again later.

Thunderbird's side is native messaging: each message is a 4-byte length in the
machine's byte order, then that many bytes of UTF-8 JSON. Huginn's side is a
local socket that carries each message whole.
"""

import os
import struct
import sys
import threading
from multiprocessing.connection import Client

from huginn import state

EXIT_NO_HUGINN = 2


def read_frame(stream) -> bytes | None:
    header = stream.read(4)
    if len(header) < 4:
        return None
    (length,) = struct.unpack("@I", header)
    body = stream.read(length)
    if len(body) < length:
        return None
    return body


def write_frame(stream, body: bytes) -> None:
    stream.write(struct.pack("@I", len(body)))
    stream.write(body)
    stream.flush()


def _to_huginn(conn, stdin) -> None:
    try:
        while (body := read_frame(stdin)) is not None:
            conn.send_bytes(body)
    except OSError:
        pass
    os._exit(0)


def _to_thunderbird(conn, stdout) -> None:
    try:
        while True:
            write_frame(stdout, conn.recv_bytes())
    except (EOFError, OSError):
        pass
    os._exit(0)


def main() -> int:
    try:
        secret = state.read_secret(state.RELAY_SECRET).encode("ascii")
        conn = Client(state.relay_address(), state.relay_family(), authkey=secret)
    except Exception:  # noqa: BLE001 - any failure means the same thing: no Huginn to talk to
        return EXIT_NO_HUGINN
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    threading.Thread(target=_to_thunderbird, args=(conn, stdout), daemon=True).start()
    _to_huginn(conn, stdin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
