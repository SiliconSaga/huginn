"""Append-only JSON-lines files: the arrival journal and the audit log."""

import json
import threading
from datetime import UTC, datetime
from pathlib import Path


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class JsonLines:
    """A file of one JSON object per line, each given a running number `n`."""

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._last = 0
        self._last_at: str | None = None
        for entry in self._read():
            self._last = entry["n"]
            self._last_at = entry.get("at")

    @property
    def last_number(self) -> int:
        return self._last

    @property
    def last_at(self) -> str | None:
        return self._last_at

    def append(self, entry: dict) -> dict:
        with self._lock:
            self._last += 1
            self._last_at = now_iso()
            record = {"n": self._last, "at": self._last_at, **entry}
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            return record

    def after(self, number: int, limit: int) -> list[dict]:
        with self._lock:
            found = []
            for entry in self._read():
                if entry["n"] > number:
                    found.append(entry)
                    if len(found) >= limit:
                        break
            return found

    def _read(self):
        if not self._path.exists():
            return
        with self._path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and isinstance(entry.get("n"), int):
                    yield entry
