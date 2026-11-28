# Huginn

A small local service that gives agents, scripts and people one interface to the owner's personal content. Each kind of content sits behind an **adapter**; callers see plain HTTP and JSON on `127.0.0.1`, two bearer tokens and one audit log.

Huginn contains no AI and does nothing on its own initiative. Something else calls it or polls it.

| Adapter | Source | Reached through | State |
|---|---|---|---|
| `mail` | Every account Thunderbird syncs | The [Muninn](https://github.com/SiliconSaga/muninn) extension, over the relay | Read-only |
| `tasks` | Google Tasks | Google's Tasks interface, with a tasks-only permission | Read; create, edit and complete in the lists you name. Never deletes |

The design, including the adapters still to come, is in the [Huginn design](https://github.com/SiliconSaga/realm-siliconsaga/blob/main/docs/plans/2026-11-27-huginn-design.md).

## Install and run

Python 3.11 or newer; no other dependencies.

```text
python -m venv .venv
.venv/Scripts/python -m pip install -e .        # .venv/bin/python on Linux
.venv/Scripts/huginn install
.venv/Scripts/huginn serve
```

`huginn install` does three things for the current user, none needing administrator rights:

- Generates the read token, the write token and the relay secret, in files only the owner's account can read.
- Writes a launcher for the relay and the manifest that describes it.
- Registers that manifest where Thunderbird looks for native-messaging programs: a value under `HKCU\Software\Mozilla\NativeMessagingHosts` on Windows, a file in `~/.mozilla/native-messaging-hosts` on Linux.

State lives in `%LOCALAPPDATA%\huginn` on Windows and `~/.config/huginn` on Linux. Set `HUGINN_HOME` to move it. Wherever it is, `huginn install` first restricts the folder to the owner's account, and stops if it cannot.

## Calling it

```text
huginn health
huginn call mail accounts.list
huginn call mail messages.search account=account1 subject=invoice
huginn call mail arrivals.list after=0
```

Or over HTTP, with a token from `huginn token read`:

```text
GET  /v1/health
POST /v1/mail/messages/search      {"account": "account1", "subject": "invoice"}
```

- The path after the adapter name is the operation with slashes for dots: `messages/search` runs `messages.search`.
- The request body is a JSON object of parameters. The answer is JSON.
- An error answer is `{"error": {"code": ..., "message": ...}}`. Codes: `bad_request`, `unauthenticated`, `denied`, `not_found`, `ambiguous`, `too_large`, `source_error`, `adapter_unavailable`, `timeout`.
- The read token runs operations that only read. An operation that changes something needs the write token, and a refusal is written to the audit log.

## The mail adapter

Its operations are Muninn's, passed through unchanged: `accounts.list`, `folders.list`, `messages.search`, `messages.get`. Muninn's README describes their parameters.

- With Thunderbird closed, mail operations answer `adapter_unavailable` and everything else works.
- When Muninn connects, Huginn asks for the permissions Thunderbird granted it. If the list holds anything beyond the ones Muninn is meant to have, above all a permission to send or delete, Huginn does not serve mail and `health` says why.
- **New mail.** Muninn reports each message as it arrives and Huginn appends it to a numbered journal. `arrivals.list` returns the entries after a given number, and works with Thunderbird closed.
- **Gaps.** Mail that arrived while Huginn or Thunderbird was down was never reported. Each time Muninn connects, the journal gets a `gap` entry, and a caller that sees one catches up with a search.

## The tasks adapter

| Op | Params | Notes |
|---|---|---|
| `lists.list` | none | Each list says whether it is `writable` |
| `tasks.list` | `list`; optional `status` (`open`, `completed`, `all`), `updated_since`, `limit`, `cursor` | Open tasks unless `status` says otherwise |
| `tasks.get` | `list`, `task` | |
| `tasks.create` | `list`, `title`; optional `notes`, `due`, `parent` | Write token |
| `tasks.update` | `list`, `task`; any of `title`, `notes`, `due` | Write token. `due: null` clears the date |
| `tasks.complete` | `list`, `task`; optional `completed: false` to reopen | Write token |

- `list` and `task` are Google's ids, which stay the same for the life of the task.
- `due` is a date such as `2026-12-15`. Google does not expose a time of day.
- To follow changes, call `tasks.list` with `status=all` and `updated_since` set to the time of the last call.
- There is no operation that deletes a task or a list.

**Which lists may be changed.** Only the ones named in `config.toml` in the state directory, by title or id. Everything else can be read but not changed:

```toml
[adapters.tasks]
write_lists = ["Agent test"]
```

**Signing in.** Huginn uses a Google client registration of your own, not one borrowed from another program.

1. In the Google Cloud console, create a project, enable the Tasks API, and create an OAuth client of type **Desktop app**. Download its JSON file.
2. Run `huginn auth google --client <that file>`. Your browser opens Google's consent page, asking for access to Tasks only.
3. A running `huginn serve` picks the sign-in up at its next request. A change to `config.toml` needs a restart.

A client left in Google's *testing* status loses its sign-in after seven days; `huginn health` reports the days left, and `huginn auth google` renews it. Tokens are kept in the state directory and never logged or returned.

## Changing things

Every operation that changes something follows the same rules, whichever adapter it belongs to:

- It needs the write token.
- `dry_run: true` in the parameters returns what would be done and changes nothing. The adapter's access rules still apply.
- `idempotency_key: "<any text>"` makes a repeat safe: a second request with the same key inside a day returns the first result and does nothing more.
- Each one, and each refusal, is a line in `audit.jsonl` in the state directory: time, token, adapter, operation, ids, target and result. Titles, subjects and bodies are never logged.

## The relay

A Thunderbird extension cannot be reached from outside; it has to open the connection itself. Muninn opens a native-messaging port, Thunderbird starts `huginn.relay`, and the relay connects to the running Huginn and copies messages both ways. It holds no logic.

- If Huginn is not running the relay exits at once and Muninn tries again later, so start order does not matter.
- The relay reaches Huginn over a named pipe on Windows and a socket file in the state directory on Linux. Both ends prove they hold the relay secret before any message passes.
- This keeps other accounts on the machine out. It does not tell Huginn apart from another program running as the owner.

## Developing

```text
.venv/Scripts/python -m pip install -e ".[dev]"
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m ruff check src/ tests/
```

The tests need neither Thunderbird nor Muninn: a fake Muninn answers from canned data, and the relay is run as a child process the way Thunderbird runs it.

## Licence

Apache 2.0.
