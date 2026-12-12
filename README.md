# Huginn

A small local service that gives agents, scripts and people one interface to the user's personal content. Each kind of content sits behind an **adapter**; callers see plain HTTP and JSON on `127.0.0.1`, two bearer tokens and one audit log.

Huginn contains no AI and does nothing on its own initiative. Something else calls it or polls it.

| Adapter | Source | Reached through | State |
|---|---|---|---|
| `mail` | Every account Thunderbird syncs | The [Muninn](https://github.com/SiliconSaga/muninn) extension, over the relay | Read-only |
| `tasks` | Google Tasks | Google's Tasks interface, with a tasks-only permission | Read; create, edit, complete and move in the lists you name. Never deletes |

The design, including the adapters still to come, is in the [Huginn design](https://github.com/SiliconSaga/realm-siliconsaga/blob/main/docs/plans/2026-11-27-huginn-design.md).

## Install and run

You need Python 3.11 or newer and a copy of this repository. Nothing else is downloaded.

1. Open a terminal in the repository folder and make Huginn its own Python environment:

   ```text
   python -m venv .venv
   .venv\Scripts\python -m pip install -e .
   ```

   On Linux the second line is `.venv/bin/python -m pip install -e .`, and `.venv/bin/huginn` replaces `.venv\Scripts\huginn` below.

2. Install it for your account. This prints each thing it does:

   ```text
   .venv\Scripts\huginn install
   ```

3. Start the service and leave the terminal open. It runs until you press Ctrl+C:

   ```text
   .venv\Scripts\huginn serve
   ```

4. In a second terminal, check that it answers:

   ```text
   .venv\Scripts\huginn health
   ```

   Each adapter is listed with `available` true or false, and a `reason` when false.

5. For mail, install the [Muninn](https://github.com/SiliconSaga/muninn) extension in Thunderbird; its README has the steps. Within a minute `huginn health` shows mail as available.
6. For tasks, follow *Signing in to Google* below.

Run these from the repository folder. `huginn` on its own is not a command your terminal knows, since nothing is added to your `PATH`; where this page writes a bare `huginn` in running text, it means `.venv\Scripts\huginn`.

`huginn install` does four things for your account, none needing administrator rights:

- Generates the read token, the write token and the relay secret, in files only your account can read.
- Writes a settings file, `config.toml`, with every setting commented out. An existing one is kept.
- Writes a launcher for the relay and the manifest that describes it.
- Registers that manifest where Thunderbird looks for native-messaging programs: a value under `HKCU\Software\Mozilla\NativeMessagingHosts` on Windows, a file in `~/.mozilla/native-messaging-hosts` on Linux.

`huginn uninstall` removes the registration, the secrets and the Google sign-in, and keeps the logs.

State lives in `%LOCALAPPDATA%\huginn` on Windows and `~/.config/huginn` on Linux. Set `HUGINN_HOME` to move it. Wherever it is, `huginn install` first restricts the folder to your account, and stops if it cannot.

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
| `tasks.move` | `list`, `task`, `to` (the list to move it to) | Write token. Both lists must be writable. A sub-task is refused: move its parent |

- `list` and `task` are Google's ids, which stay the same for the life of the task.
- `due` is a date such as `2026-12-15`. Google does not expose a time of day.
- To follow changes, call `tasks.list` with `status=all` and `updated_since` set to the time of the last call.
- There is no operation that deletes a task or a list.

**Which lists may be changed.** Only the ones named under `write_lists` in the settings file, by title or id. Everything else can be read but not changed. *Signing in to Google* below ends with the steps.

### Signing in to Google

Huginn signs in with a Google client registration of your own, not one borrowed from another program. Setting that up is a one-time job in the Google Cloud console and costs nothing. Google renames its console pages now and then; the names below are the ones to look for.

**Create the client**

1. Open [console.cloud.google.com](https://console.cloud.google.com/), signed in as the Google account whose tasks you want to reach.
2. Create a project: the project picker at the top, then **New project**. Any name will do, for example `huginn`. Make sure it is the selected project for the next steps.
3. Enable the Tasks interface: **APIs & Services → Library**, search for **Google Tasks API**, open it and press **Enable**.
4. Set up the consent screen: **APIs & Services → OAuth consent screen** (also shown as **Google Auth Platform**), then **Get started**.
   - App name: anything, for example `Huginn`. Support email: your own.
   - Audience: **External**.
   - Contact email: your own. Accept the policy and create.
5. Add yourself as a tester: under **Audience**, find **Test users**, press **Add users** and enter your own Google address. Leave the publishing status at **Testing**.
6. Create the client: under **Clients** (or **Credentials → Create credentials → OAuth client ID**), choose application type **Desktop app**, give it any name and create it. If the form offers **Use this client for an AI-powered agent**, Huginn works with it ticked; the choice cannot be changed afterwards.
7. Download the client's JSON file from the dialog that follows, or from the download icon beside the client in the list. Keep it out of any repository: it holds the client's secret.

**Sign in**

In a terminal in the repository folder, the same place you ran `huginn install`:

```text
.venv\Scripts\huginn auth google --client C:\path\to\client_secret_....json
```

Give the full path to the file you downloaded. On Linux the program is `.venv/bin/huginn`.

- The command copies the client file into Huginn's state directory, opens your browser at Google's consent page and waits there until you finish. `huginn serve` takes no part in this and does not need to be running.
- Google warns that it has not verified the app. That is expected for a client you made yourself: choose **Continue**.
- The page asks for one permission, to see and change your tasks. Tick it if it is shown as a checkbox, and continue.
- The browser then says Huginn is signed in, and the command ends. A running `huginn serve` uses the new sign-in from its next request on.
- If no browser opens, the command prints the address to visit.

**Keeping it signed in**

- While the consent screen is in **Testing**, Google withdraws the sign-in after seven days. `huginn health` reports the days left under `days_left_if_testing_client`.
- To renew, run `.venv\Scripts\huginn auth google` again, with no `--client` this time.
- Tokens are kept in the state directory, readable by your account only, and are never logged or returned to a caller.

**Check it, and choose what may be changed**

1. Stop `huginn serve` with Ctrl+C and start it again, then list your task lists:

   ```text
   .venv\Scripts\huginn call tasks lists.list
   ```

   Every list shows `writable: false` until you name it in the settings file.

2. Open the settings file, `config.toml` in the state directory: `%LOCALAPPDATA%\huginn\config.toml` on Windows, `~/.config/huginn/config.toml` on Linux. `huginn install` puts it there with every setting commented out; if it is missing, run `.venv\Scripts\huginn install` again, which keeps your tokens.
3. Name the lists agents may change, by title or id, by removing the `# ` in front of these two lines and editing the names:

   ```toml
   [adapters.tasks]
   write_lists = ["Agent test"]
   ```

4. Restart `huginn serve`. `lists.list` now shows those lists as `writable: true`.
5. Try a change without making it, using a list id from `lists.list`. `--write` sends the write token; without it `huginn call` sends the read token and the change is refused:

   ```text
   .venv\Scripts\huginn call tasks tasks.create --write list=<list id> title="Test from Huginn" dry_run=true
   ```

   Run it again without `dry_run=true` and the task appears in Google Tasks.

**If it goes wrong**

| What you see | Cause |
|---|---|
| `Error 403: access_denied` in the browser | Your address is not in **Test users** (step 5) |
| `no Google client is registered` | `--client` has not been given yet, or the file is not a Desktop app client |
| `the Google sign-in has expired or was withdrawn` | The seven days are up; run `huginn auth google` |
| `Google answered 403` on every call | The Tasks interface is not enabled in the project (step 3) |

## Changing things

Every operation that changes something follows the same rules, whichever adapter it belongs to:

- It needs the write token. `huginn call` sends it only when given `--write`.
- `dry_run: true` in the parameters returns what would be done and changes nothing. The adapter's access rules still apply.
- `idempotency_key: "<any text>"` makes a repeat safe: a second request with the same key inside a day returns the first result and does nothing more.
- Each one, and each refusal, is a line in `audit.jsonl` in the state directory: time, token, adapter, operation, ids, target and result. Titles, subjects and bodies are never logged.

`huginn audit` shows the latest lines as a table:

```text
when              result  op                what                     where
----------------  ------  ----------------  -----------------------  --------------------------
2026-12-03 19:25  ok      tasks tasks.move  Timed test task to move  Default List -> Agent test
```

- Times are in your own time zone. `--last 50` shows more lines than the usual 20.
- With `huginn serve` running, list and task ids are replaced by their current titles, looked up as the table is drawn. An id is shown where a title cannot be found, and `--ids` shows ids throughout.

## The relay

A Thunderbird extension cannot be reached from outside; it has to open the connection itself. Muninn opens a native-messaging port, Thunderbird starts `huginn.relay`, and the relay connects to the running Huginn and copies messages both ways. It holds no logic.

- If Huginn is not running the relay exits at once and Muninn tries again later, so start order does not matter.
- The relay reaches Huginn over a named pipe on Windows and a socket file in the state directory on Linux. Both ends prove they hold the relay secret before any message passes.
- This keeps other accounts on the machine out. On Windows another account can open the pipe, but it cannot pass the secret check and is dropped after a few seconds without holding up the real relay.
- It does not tell Huginn apart from another program running as you, which can read the same secret.

## Developing

```text
.venv/Scripts/python -m pip install -e ".[dev]"
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m ruff check src/ tests/
```

The tests need neither Thunderbird nor Muninn: a fake Muninn answers from canned data, and the relay is run as a child process the way Thunderbird runs it.

## Licence

Apache 2.0.
