"""The tasks adapter: Google Tasks, reached directly with a tasks-only permission.

It can create, edit, complete and move tasks in the lists the configuration names. It
has no operation that deletes a task or a list, although Google's permission
would allow it.
"""

from datetime import UTC, date, datetime
from urllib.parse import quote

from huginn.errors import HuginnError
from huginn.google import GoogleApi, GoogleAuth

BASE_URL = "https://tasks.googleapis.com/tasks/v1"
MAX_PAGE = 100


def _text(params: dict, key: str, required: bool = True) -> str | None:
    value = params.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value):
        raise HuginnError("bad_request", f"'{key}' must be text" + (" and is required" * required))
    return value


def _due_to_google(value) -> str | None:
    """Google stores a due date as a timestamp at midnight UTC and ignores the time of day."""
    if value is None:
        return None
    try:
        return date.fromisoformat(value).isoformat() + "T00:00:00.000Z"
    except (TypeError, ValueError):
        raise HuginnError("bad_request", "'due' must be a date like 2026-12-15, or null") from None


def shape_task(list_id: str, task: dict) -> dict:
    return {
        "id": task.get("id"),
        "list": list_id,
        "title": task.get("title", ""),
        "notes": task.get("notes", ""),
        "status": "completed" if task.get("status") == "completed" else "open",
        "due": task["due"][:10] if task.get("due") else None,
        "completed_at": task.get("completed"),
        "updated": task.get("updated"),
        "parent": task.get("parent"),
        "links": task.get("links", []),
        "web_link": task.get("webViewLink"),
    }


class TasksAdapter:
    name = "tasks"
    ops = {
        "lists.list": "read",
        "tasks.list": "read",
        "tasks.get": "read",
        "tasks.create": "write",
        "tasks.update": "write",
        "tasks.complete": "write",
        "tasks.move": "write",
    }

    def __init__(self, auth: GoogleAuth, write_lists: list[str], base_url: str = BASE_URL):
        self._auth = auth
        self._api = GoogleApi(auth, base_url)
        self._write_lists = set(write_lists)

    # -- called by the core -------------------------------------------------

    def health(self) -> dict:
        report = self._auth.status()
        reason = None
        try:
            self._auth.client()
        except HuginnError as error:
            reason = error.message
        if reason is None and not report["signed_in"]:
            reason = "not signed in to Google; run `huginn auth google`"
        report["available"] = reason is None
        if reason:
            report["reason"] = reason
        report["write_lists"] = sorted(self._write_lists)
        return report

    def call(self, op: str, params: dict):
        if op == "lists.list":
            return {"lists": [self._shape_list(item) for item in self._lists()]}
        list_id = _text(params, "list")
        if op == "tasks.get":
            task = self._api.request("GET", self._task_path(list_id, _text(params, "task")))
            return {"task": shape_task(list_id, task)}
        return self._list_tasks(list_id, params)

    def describe(self, op: str, params: dict) -> dict:
        task, list_id = params.get("task"), params.get("list")
        # A create names no existing task; a `task` sent with one is ignored, not recorded.
        if op == "tasks.create":
            task = None
        record = {
            "ids": [task] if isinstance(task, str) else [],
            "target": list_id if isinstance(list_id, str) else None,
        }
        if op == "tasks.move":
            record["to"] = params["to"] if isinstance(params.get("to"), str) else None
        return record

    def made_ids(self, op: str, result: dict) -> list[str]:
        """The id of a task a change created, for the audit line."""
        made = result.get("task", {}).get("id") if op == "tasks.create" else None
        return [made] if isinstance(made, str) else []

    def change(self, op: str, params: dict, dry_run: bool):
        list_id = _text(params, "list")
        if op == "tasks.move":
            return self._move(list_id, params, dry_run)
        self._check_writable(list_id)
        if op == "tasks.create":
            fields = {"title": _text(params, "title")}
            if params.get("notes") is not None:
                fields["notes"] = _text(params, "notes")
            if params.get("due") is not None:
                fields["due"] = _due_to_google(params["due"])
            parent = _text(params, "parent", required=False)
            if dry_run:
                would = {"op": op, "list": list_id, "set": fields}
                if parent is not None:
                    would["parent"] = parent
                return {"dry_run": True, "would": would}
            created = self._api.request(
                "POST", f"/lists/{quote(list_id, safe='')}/tasks", {"parent": parent}, fields
            )
            return {"task": shape_task(list_id, created)}

        task_id = _text(params, "task")
        if op == "tasks.update":
            fields = {}
            for key in ("title", "notes"):
                if key in params:
                    fields[key] = _text(params, key, required=key == "title")
            if "due" in params:
                fields["due"] = _due_to_google(params["due"])
            if not fields:
                raise HuginnError("bad_request", "give at least one of 'title', 'notes', 'due'")
        else:  # tasks.complete
            completed = params.get("completed", True)
            if not isinstance(completed, bool):
                raise HuginnError("bad_request", "'completed' must be true or false")
            fields = (
                {"status": "completed"}
                if completed
                else {"status": "needsAction", "completed": None}
            )
        if dry_run:
            would = {"op": op, "list": list_id, "task": task_id, "set": fields}
            return {"dry_run": True, "would": would}
        changed = self._api.request("PATCH", self._task_path(list_id, task_id), None, fields)
        return {"task": shape_task(list_id, changed)}

    def _move(self, list_id: str, params: dict, dry_run: bool):
        """Move a task to another list.

        It leaves one list and enters the other, so both must be writable.
        """
        task_id, to = _text(params, "task"), _text(params, "to")
        if to == list_id:
            raise HuginnError("bad_request", "'to' must be a different list")
        self._check_writable(list_id, to)
        # Google puts a moved task at the top level of the other list, which
        # would quietly cut a sub-task loose from its parent.
        if self._api.request("GET", self._task_path(list_id, task_id)).get("parent"):
            raise HuginnError(
                "bad_request", "that is a sub-task and cannot be moved on its own; move its parent"
            )
        if dry_run:
            would = {"op": "tasks.move", "list": list_id, "task": task_id, "to": to}
            return {"dry_run": True, "would": would}
        moved = self._api.request(
            "POST", self._task_path(list_id, task_id) + "/move", {"destinationTasklist": to}
        )
        return {"task": shape_task(to, moved)}

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _task_path(list_id: str, task_id: str) -> str:
        return f"/lists/{quote(list_id, safe='')}/tasks/{quote(task_id, safe='')}"

    def _lists(self) -> list[dict]:
        # Always asked afresh. A list named by title in write_lists stops being
        # writable the moment it is renamed, which a remembered copy would miss.
        found, token = [], None
        while True:
            page = self._api.request(
                "GET", "/users/@me/lists", {"maxResults": MAX_PAGE, "pageToken": token}
            )
            found.extend(page.get("items", []))
            token = page.get("nextPageToken")
            if not token:
                break
        return found

    def _writable(self, item: dict) -> bool:
        return item.get("id") in self._write_lists or item.get("title") in self._write_lists

    def _shape_list(self, item: dict) -> dict:
        return {
            "id": item.get("id"),
            "title": item.get("title", ""),
            "updated": item.get("updated"),
            "writable": self._writable(item),
        }

    def _check_writable(self, *list_ids: str) -> None:
        found = {item.get("id"): item for item in self._lists()}
        for list_id in list_ids:
            if list_id not in found:
                raise HuginnError("not_found", f"Google has no list with the id '{list_id}'")
            if not self._writable(found[list_id]):
                raise HuginnError(
                    "denied",
                    f"the list '{list_id}' is not named in write_lists in Huginn's configuration",
                )

    def _list_tasks(self, list_id: str, params: dict) -> dict:
        status = params.get("status", "open")
        if status not in ("open", "completed", "all"):
            raise HuginnError("bad_request", "'status' must be open, completed or all")
        limit = params.get("limit", MAX_PAGE)
        if not isinstance(limit, int) or limit < 1:
            raise HuginnError("bad_request", "'limit' must be a whole number above zero")
        since = _text(params, "updated_since", required=False)
        if since is not None:
            # Google needs a time with its zone. One without could mean any of
            # 24 hours, so it is refused here, not guessed at or passed on.
            try:
                moment = datetime.fromisoformat(since)
            except ValueError:
                moment = None
            if moment is None or moment.tzinfo is None:
                raise HuginnError(
                    "bad_request", "'updated_since' must be a time like 2026-11-28T09:00:00Z"
                )
            since = moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
        include_done = "true" if status != "open" else "false"
        page = self._api.request(
            "GET",
            f"/lists/{quote(list_id, safe='')}/tasks",
            {
                "maxResults": min(limit, MAX_PAGE),
                "pageToken": _text(params, "cursor", required=False),
                "updatedMin": since,
                "showCompleted": include_done,
                # Tasks completed in Google's own apps are marked hidden.
                "showHidden": include_done,
            },
        )
        tasks = [
            shape_task(list_id, item) for item in page.get("items", []) if not item.get("deleted")
        ]
        if status == "completed":
            tasks = [task for task in tasks if task["status"] == "completed"]
        return {"tasks": tasks, "cursor": page.get("nextPageToken")}
