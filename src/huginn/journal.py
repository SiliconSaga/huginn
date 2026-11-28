"""Append-only JSON-lines files: the arrival journal and the audit log."""

import json
import threading
from datetime import UTC, datetime
from pathlib import Path


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class JsonLines:
    """A file of one JSON object per line, each given a running number `n` and a time `at`."""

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
            # The number and time are the journal's own; an entry cannot override them.
            record = {**entry, "n": self._last + 1, "at": now_iso()}
            line = json.dumps(record, ensure_ascii=False) + "\n"
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a+b") as handle:
                # A write cut short earlier leaves a line with no end; finish it so
                # this record starts on a line of its own.
                handle.seek(0, 2)
                if handle.tell() > 0:
                    handle.seek(-1, 2)
                    if handle.read(1) != b"\n":
                        handle.write(b"\n")
                handle.write(line.encode("utf-8"))
            # Only a record that reached the file counts.
            self._last, self._last_at = record["n"], record["at"]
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
