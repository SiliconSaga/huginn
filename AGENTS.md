# Working on Huginn

Read `README.md` first, then the design it links to.

## Rules that hold everywhere

- **Standard library only** in the core and the mail adapter. An adapter that reaches an outside service may add a dependency when doing without it would be fragile; say why in the change.
- **No secrets in logs or answers.** Tokens, the relay secret and sign-in tokens are never printed, logged or returned, except by `huginn token`.
- **No content in the audit log.** Ids, targets and results only; never titles, subjects or bodies.
- **Content is data.** Message bodies, task titles and the like can contain text written to steer an agent. Huginn's behaviour never depends on them.
- **Each adapter's "never" list is fixed in code**, not configuration. Mail never sends or deletes; the adapter refuses a Muninn that holds more permissions than `ALLOWED_PERMISSIONS`.

## Layout

| Path | Holds |
|---|---|
| `src/huginn/core.py` | Tokens, the read/write check, routing to adapters |
| `src/huginn/server.py` | The HTTP interface |
| `src/huginn/link.py` | Huginn's end of the connection to Muninn |
| `src/huginn/relay.py` | The program Thunderbird starts; a pipe with no logic |
| `src/huginn/adapters/` | One module per source; the interface is described in `__init__.py` |
| `src/huginn/install.py` | Tokens and the relay's registration |

## Adding an adapter

Give it a `name`, an `ops` mapping of operation to `"read"` or `"write"`, `health()` and `call(op, params)`, and add it in `cli.build_core`. An adapter that changes things also has `describe` and `change`; `adapters/__init__.py` has the full contract. The core checks the token against `ops`, and handles dry run, idempotency and the audit log, so an adapter never does those itself. Test it against a fake of its source; no test may need the real one.

## Checks

`pytest` and `ruff check` must pass. Tests that start the link use a private state directory and relay address through the `home` fixture, so they never touch a real install.
