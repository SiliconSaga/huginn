"""The core: tokens, the read/write check, the audit log, and routing to adapters."""

import hmac

from huginn import __version__
from huginn.errors import HuginnError
from huginn.journal import JsonLines


class Core:
    def __init__(self, read_token: str, write_token: str, audit: JsonLines):
        self._tokens = {"read": read_token, "write": write_token}
        self._audit = audit
        self._adapters: dict = {}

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
        if needs == "write" and role != "write":
            self._audit.append(
                {"token": role, "adapter": adapter_name, "op": op, "result": "denied"}
            )
            raise HuginnError("denied", f"'{op}' changes things and needs the write token")
        return adapter.call(op, params)
