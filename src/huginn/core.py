"""The core: tokens, the read/write check, dry run, idempotency, the audit log, and routing."""

import hmac
import json
import os
import threading
import time
from pathlib import Path

from huginn import __version__
from huginn.errors import HuginnError
from huginn.journal import JsonLines

IDEMPOTENCY_SECONDS = 24 * 60 * 60


class Idempotency:
    """Results of keyed changes, remembered for a day so a repeat does nothing more."""

    def __init__(self, path: Path | None):
        self._path = path
        self._entries: dict[str, dict] = {}
        if path is not None and path.exists():
            try:
                self._entries = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                self._entries = {}

    def get(self, key: str):
        entry = self._entries.get(key)
        if entry is None or time.time() - entry["at"] > IDEMPOTENCY_SECONDS:
            return None
        return entry

    def put(self, key: str, result) -> None:
        now = time.time()
        self._entries = {
            k: v for k, v in self._entries.items() if now - v["at"] <= IDEMPOTENCY_SECONDS
        }
        self._entries[key] = {"at": now, "result": result}
        if self._path is not None:
            # Written beside the file and moved into place: a write cut short
            # must not empty the record, or a repeat would run a second time.
            temporary = self._path.with_name(self._path.name + ".tmp")
            temporary.write_text(json.dumps(self._entries), encoding="utf-8")
            os.replace(temporary, self._path)


class Core:
    def __init__(
        self,
        read_token: str,
        write_token: str,
        audit: JsonLines,
        idempotency_path: Path | None = None,
    ):
        self._tokens = {"read": read_token, "write": write_token}
        self._audit = audit
        self._adapters: dict = {}
        self._idempotency = Idempotency(idempotency_path)
        self._change_lock = threading.Lock()

    def add(self, adapter) -> None:
        self._adapters[adapter.name] = adapter

    def role_for(self, token: str | None) -> str:
        """The role a bearer token carries. Every token is compared, so timing tells nothing."""
        found = None
        for role, expected in self._tokens.items():
            if token is not None and hmac.compare_digest(token.encode(), expected.encode()):
                found = role
        if found is None:
            raise HuginnError("unauthenticated", "a valid bearer token is required")
        return found

    def health(self) -> dict:
        return {
            "huginn": {"version": __version__},
            "adapters": {name: adapter.health() for name, adapter in self._adapters.items()},
        }

    def call(self, role: str, adapter_name: str, op: str, params: dict):
        adapter = self._adapters.get(adapter_name)
        if adapter is None:
            raise HuginnError("not_found", f"no adapter named '{adapter_name}'")
        needs = adapter.ops.get(op)
        if needs is None:
            raise HuginnError("not_found", f"the {adapter_name} adapter has no operation '{op}'")
        if needs == "write":
            return self._change(role, adapter, op, dict(params))
        return adapter.call(op, params)

    def _change(self, role: str, adapter, op: str, params: dict):
        dry_run = params.pop("dry_run", False)
        key = params.pop("idempotency_key", None)
        record = {"token": role, "adapter": adapter.name, "op": op, **adapter.describe(op, params)}

        # Every attempt leaves a line, so the refusals below are recorded too.
        # The token is checked first: without it, nothing else about the request matters.
        if role != "write":
            self._audit.append({**record, "result": "denied"})
            raise HuginnError("denied", f"'{op}' changes things and needs the write token")
        problem = None
        if not isinstance(dry_run, bool):
            problem = "'dry_run' must be true or false"
        elif key is not None and (not isinstance(key, str) or not key):
            problem = "'idempotency_key' must be a non-empty string"
        if problem:
            self._audit.append({**record, "result": "bad_request"})
            raise HuginnError("bad_request", problem)

        # One change at a time: a repeat with the same key must see the first one's result.
        with self._change_lock:
            stored_key = f"{adapter.name}/{op}/{key}"
            if key and not dry_run:
                earlier = self._idempotency.get(stored_key)
                if earlier is not None:
                    self._audit.append({**record, "result": "repeat"})
                    return earlier["result"]
            try:
                result = adapter.change(op, params, dry_run)
            except HuginnError as error:
                self._audit.append({**record, "result": error.code})
                raise
            # Remembered before the audit line is written: if that write fails, the
            # change has still happened, and a repeat with the same key must not make it twice.
            if key and not dry_run:
                self._idempotency.put(stored_key, result)
            # Something newly made has no id until now; record it so the line says what was made.
            made = getattr(adapter, "made_ids", None)
            if made is not None and not dry_run and not record.get("ids"):
                record["ids"] = made(op, result)
            self._audit.append({**record, "result": "dry_run" if dry_run else "ok"})
            return result
