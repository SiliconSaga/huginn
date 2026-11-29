"""Huginn's end of the connection to Muninn.

Huginn listens on a local socket. The relay, started by Thunderbird, connects to
it and passes messages through. Both sides prove they hold the relay secret
before anything else is exchanged, using the standard library's challenge and
answer in both directions. The secret, not the socket's access list, is what
keeps other accounts out.

One Muninn is connected at a time. A new connection replaces the old one.
"""

import itertools
import json
import os
import socket
import stat
import threading
import time
from multiprocessing import AuthenticationError
from multiprocessing.connection import Connection, Listener, answer_challenge, deliver_challenge

from huginn.errors import STATUS, HuginnError

# Thunderbird refuses a message to an extension that is larger than 1 MB.
MAX_REQUEST_BYTES = 1_000_000
MAX_ANSWER_BYTES = 64 * 1024 * 1024


HANDSHAKE_SECONDS = 5.0
# Connections that may be part-way through the secret check at once. The real
# relay is one; the rest is room for strangers before they are turned away.
MAX_GREETINGS = 16


class _Impatient:
    """A connection whose reads give up at a deadline; used only for the secret check."""

    def __init__(self, conn: Connection, deadline: float):
        self._conn = conn
        self._deadline = deadline

    def send_bytes(self, data) -> None:
        self._conn.send_bytes(data)

    def recv_bytes(self, maxlength=None) -> bytes:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0 or not self._conn.poll(remaining):
            raise AuthenticationError("no answer to the secret check in time")
        return self._conn.recv_bytes(maxlength)


def _cut_off(conn: Connection, family: str) -> None:
    """Make a read that is stuck on this connection fail.

    A Windows pipe hands over whole messages, so waiting for one to be ready is
    enough there. A Unix socket is a stream: a peer can send one byte of a
    message and stop, and the read then waits for the rest. Shutting the socket
    down ends that wait; closing it would not.
    """
    if family != "AF_UNIX":
        return
    try:
        with socket.socket(fileno=os.dup(conn.fileno())) as raw:
            raw.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _Waiter:
    def __init__(self):
        self.event = threading.Event()
        self.result = None
        self.error: HuginnError | None = None


class MuninnLink:
    def __init__(
        self,
        address: str,
        family: str,
        secret: bytes,
        *,
        on_connect=None,
        on_disconnect=None,
        on_event=None,
    ):
        self._address = address
        self._family = family
        self._secret = secret
        self.on_connect = on_connect
        self.on_disconnect = on_disconnect
        self.on_event = on_event
        self._listener: Listener | None = None
        self._conn: Connection | None = None
        # The connection `on_connect` has accepted; requests travel on no other.
        self._accepted: Connection | None = None
        self._state_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending: dict[str, _Waiter] = {}
        self._ids = itertools.count(1)
        self._stopped = threading.Event()
        self._greetings = threading.BoundedSemaphore(MAX_GREETINGS)
        self._adopt_lock = threading.Lock()

    def start(self) -> None:
        if self._family == "AF_UNIX":
            self._clear_stale_socket()
        # No authkey here: the listener would then do the secret check inside
        # accept(), where one silent client holds up everyone behind it.
        self._listener = Listener(self._address, self._family)
        threading.Thread(target=self._accept_loop, name="huginn-link-accept", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()
        with self._state_lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass

    def _clear_stale_socket(self) -> None:
        """Remove a socket file left by a Huginn that died; refuse to replace a live one."""
        try:
            mode = os.stat(self._address).st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(mode):
            raise HuginnError(
                "adapter_unavailable",
                f"{self._address} exists and is not a socket; not replacing it",
            )
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.settimeout(1.0)
            probe.connect(self._address)
        except ConnectionRefusedError:
            # Nothing is listening: the file is left over. Any other failure
            # proves nothing, and is raised rather than acted on.
            os.unlink(self._address)
        else:
            raise HuginnError("adapter_unavailable", "another Huginn is already running")
        finally:
            probe.close()

    @property
    def connected(self) -> bool:
        with self._state_lock:
            return self._conn is not None

    def request(self, op: str, params: dict, timeout: float = 30.0, *, vetting: bool = False):
        """Ask Muninn for something.

        Only `on_connect` passes `vetting`: every other request is refused until
        `on_connect` has called `accept` for the connection it would travel on. The check
        is made here, on the connection itself, so no caller can reach a Muninn
        that has not been looked at, whatever it believed a moment ago.
        """
        with self._state_lock:
            conn = self._conn
            accepted = conn is not None and conn is self._accepted
        if conn is None:
            raise HuginnError("adapter_unavailable", "Muninn is not connected")
        if not accepted and not vetting:
            raise HuginnError("adapter_unavailable", "Muninn has connected and is being checked")
        request_id = str(next(self._ids))
        payload = json.dumps({"id": request_id, "op": op, "params": params}).encode("utf-8")
        if len(payload) > MAX_REQUEST_BYTES:
            raise HuginnError("too_large", "the request is too large to pass to Thunderbird")
        waiter = _Waiter()
        late = HuginnError("timeout", f"Muninn did not answer '{op}' within {timeout:g} s")
        deadline = time.monotonic() + timeout
        # One deadline covers waiting for the line, sending and the answer. A send
        # that is itself stuck (the relay stopped reading) holds the line, and the
        # requests behind it time out here.
        if not self._send_lock.acquire(timeout=timeout):
            raise late
        try:
            with self._state_lock:
                if self._conn is not conn:
                    raise HuginnError("adapter_unavailable", "the connection to Muninn dropped")
                self._pending[request_id] = waiter
            conn.send_bytes(payload)
        except (OSError, ValueError):
            self._pending.pop(request_id, None)
            raise HuginnError("adapter_unavailable", "the connection to Muninn dropped") from None
        finally:
            self._send_lock.release()
        if not waiter.event.wait(max(0.0, deadline - time.monotonic())):
            self._pending.pop(request_id, None)
            raise late
        if waiter.error is not None:
            raise waiter.error
        return waiter.result

    def _accept_loop(self) -> None:
        while not self._stopped.is_set():
            try:
                conn = self._listener.accept()
            except (EOFError, OSError):
                if self._stopped.is_set():
                    return
                time.sleep(0.2)
                continue
            # A flood of silent connections is turned away at the door rather
            # than given a thread each; the real relay tries again shortly.
            if not self._greetings.acquire(blocking=False):
                self._drop(conn)
                continue
            try:
                threading.Thread(
                    target=self._greet, args=(conn,), name="huginn-link-greet", daemon=True
                ).start()
            except RuntimeError:  # the system would not start another thread
                self._greetings.release()
                self._drop(conn)

    def _greet(self, conn: Connection) -> None:
        """Check that the newcomer holds the relay secret, and prove that Huginn does.

        On Windows any account on the machine can open the pipe. One that cannot
        answer is dropped after a few seconds, on a thread of its own, so it
        neither gets in nor keeps the real relay waiting.
        """
        finished = threading.Lock()
        outcome = {"done": False}

        def give_up():
            with finished:
                if not outcome["done"]:
                    _cut_off(conn, self._family)

        # One deadline for the whole exchange, however many reads it takes.
        watchdog = threading.Timer(HANDSHAKE_SECONDS, give_up)
        watchdog.daemon = True
        patient = _Impatient(conn, time.monotonic() + HANDSHAKE_SECONDS)
        try:
            watchdog.start()
            deliver_challenge(patient, self._secret)
            answer_challenge(patient, self._secret)
            with finished:
                outcome["done"] = True
        except (AuthenticationError, EOFError, OSError, ValueError, RuntimeError):
            self._drop(conn)
            return
        finally:
            watchdog.cancel()
            self._greetings.release()
        self._adopt(conn)

    def _adopt(self, conn: Connection) -> None:
        # One adoption at a time, through to the end of `on_connect`. Otherwise a
        # second connection could become the current one while the first is still
        # being vetted, and the first's verdict would then be applied to the second.
        with self._adopt_lock:
            self._adopt_locked(conn)

    def _adopt_locked(self, conn: Connection) -> None:
        with self._state_lock:
            old, self._conn = self._conn, conn
            self._fail_pending("the connection to Muninn was replaced")
        if old is not None:
            old.close()
            # What was known about the old Muninn says nothing about the new one.
            if self.on_disconnect is not None:
                self.on_disconnect()
        threading.Thread(
            target=self._read_loop, args=(conn,), name="huginn-link-read", daemon=True
        ).start()

        def accept():
            with self._state_lock:
                if self._conn is conn:
                    self._accepted = conn

        if self.on_connect is None:
            # Nobody asked to look at newcomers first.
            accept()
            return
        try:
            self.on_connect(accept)
        except Exception:  # noqa: BLE001 - a failed greeting must not stop the accept loop
            self._drop(conn)

    def _drop(self, conn: Connection) -> None:
        """Close a connection; its read loop then reports the disconnect."""
        try:
            conn.close()
        except OSError:
            pass

    def _read_loop(self, conn: Connection) -> None:
        try:
            while True:
                raw = conn.recv_bytes(MAX_ANSWER_BYTES)
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        except (EOFError, OSError):
            pass
        finally:
            with self._state_lock:
                current = self._conn is conn
                if current:
                    self._conn = None
                    self._fail_pending("the connection to Muninn dropped")
            if current and self.on_disconnect is not None and not self._stopped.is_set():
                # Waits for a vetting in progress, so "disconnected" is never
                # overwritten by a verdict reached just before the drop; and says
                # nothing if another Muninn has connected in the meantime.
                with self._adopt_lock:
                    if not self.connected:
                        self.on_disconnect()

    def _dispatch(self, message: dict) -> None:
        if "event" in message:
            if self.on_event is not None:
                self.on_event(message)
            return
        waiter = self._pending.pop(str(message.get("id")), None)
        if waiter is None:
            return
        if "error" in message:
            error = message["error"] if isinstance(message["error"], dict) else {}
            code = error.get("code")
            if code not in STATUS or code == "unauthenticated":
                code = "source_error"
            waiter.error = HuginnError(code, str(error.get("message", "Muninn reported an error")))
        else:
            waiter.result = message.get("result")
        waiter.event.set()

    def _fail_pending(self, reason: str) -> None:
        pending, self._pending = self._pending, {}
        for waiter in pending.values():
            waiter.error = HuginnError("adapter_unavailable", reason)
            waiter.event.set()
