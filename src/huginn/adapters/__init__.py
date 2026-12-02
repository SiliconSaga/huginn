"""Adapters: one module per source Huginn can reach.

An adapter is an object with:

- `name`: the path segment its endpoints live under.
- `ops`: a mapping of operation name to "read" or "write". An operation that is
  not in the mapping does not exist. The core checks the caller's token against
  this before the adapter is called.
- `health()`: a dict with at least `available`.
- `call(op, params)`: runs one reading operation and returns a JSON-ready
  result, or raises HuginnError.

An adapter with "write" operations also has:

- `describe(op, params)`: what a changing request is aimed at, as a dict with
  `ids` and `target`, for the audit log. It must not include content such as
  titles or bodies, and must not raise.
- `change(op, params, dry_run)`: checks the adapter's own access rules, then
  makes the change, or with `dry_run` only says what it would do. Returns a
  JSON-ready result.
"""
