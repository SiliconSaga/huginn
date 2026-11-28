"""Adapters: one module per source Huginn can reach.

An adapter is an object with:

- `name`: the path segment its endpoints live under.
- `ops`: a mapping of operation name to "read" or "write". An operation that is
  not in the mapping does not exist. The core checks the caller's token against
  this before the adapter is called.
- `health()`: a dict with at least `available`.
- `call(op, params)`: runs one operation and returns a JSON-ready result, or
  raises HuginnError.
"""
