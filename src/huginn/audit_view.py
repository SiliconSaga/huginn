"""`huginn audit`: the audit log as a table a person can scan.

The log holds ids only. Names are looked up when the table is drawn, and an id
is shown where a name cannot be found.
"""

from datetime import datetime

COLUMNS = ("when", "result", "op", "what", "where")


def local_time(at: str | None) -> str:
    try:
        return datetime.fromisoformat(at).astimezone().strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return at or ""


def rows(entries: list[dict], list_title, task_title) -> list[tuple[str, ...]]:
    """One row per audit line.

    `list_title(list_id)` and `task_title(list_id, task_id)` return a name, or
    None when there is none to be had.
    """
    # The log is a file anyone holding the account could have edited by hand,
    # so nothing in a line is trusted to have the right type.
    def text(value) -> str | None:
        return value if isinstance(value, str) and value else None

    entries = [
        {
            **{key: text(entry.get(key)) for key in ("at", "result", "adapter", "op")},
            "target": text(entry.get("target")),
            "to": text(entry.get("to")),
            "ids": [i for i in ids if text(i)] if isinstance(ids := entry.get("ids"), list) else [],
        }
        for entry in entries
    ]
    found = []
    lookups = list_title, task_title
    for entry in entries:
        # Only the tasks adapter's ids have names to look up.
        named = entry.get("adapter") == "tasks"
        list_title, task_title = lookups if named else (lambda _: None, lambda *_: None)
        source, to = entry.get("target"), entry.get("to")
        # A moved task is now in the list it was moved to; one whose move was
        # refused or only tried may be in either by now.
        first, second = (to, source) if to and entry.get("result") == "ok" else (source, to)
        ids = entry.get("ids") or []
        what = ", ".join(
            task_title(first, task) or task_title(second, task) or task for task in ids
        )
        where = list_title(source) or source or ""
        if to:
            where += " -> " + (list_title(to) or to)
        found.append(
            (
                local_time(entry.get("at")),
                entry["result"] or "",
                f"{entry['adapter'] or ''} {entry['op'] or ''}".strip(),
                what,
                where,
            )
        )
    return found


def visible(cell: str) -> str:
    """The cell with anything that is not a printable character written out as an escape.

    An id or a title can hold a line break or a terminal control sequence,
    which would otherwise draw false rows or wipe the screen.
    """
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in cell
    )


def table(found: list[tuple[str, ...]]) -> str:
    if not found:
        return "The audit log is empty."
    found = [tuple(visible(cell) for cell in row) for row in found]
    widths = [max(len(row[i]) for row in [COLUMNS, *found]) for i in range(len(COLUMNS))]
    lines = [COLUMNS, tuple("-" * width for width in widths), *found]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in lines
    )
