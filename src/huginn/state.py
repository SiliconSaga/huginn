"""Where Huginn keeps its files, and how it reads and writes its secrets.

Everything lives in one directory that only the owner's account can read. On
Windows that is a folder under %LOCALAPPDATA%, which inherits an owner-only
access list; elsewhere the directory is created with mode 0700 and each secret
with mode 0600.
"""

import getpass
import os
import secrets
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PORT = 47631

READ_TOKEN = "read.token"  # noqa: S105 - a file name, not a secret
WRITE_TOKEN = "write.token"  # noqa: S105
RELAY_SECRET = "relay.secret"  # noqa: S105


def state_dir() -> Path:
    override = os.environ.get("HUGINN_HOME")
    if override:
        return Path(override)
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "huginn"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "huginn"


def ensure_state_dir() -> Path:
    path = state_dir()
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        path.chmod(0o700)
    return path


def relay_address() -> str:
    """The local socket the relay connects to: a named pipe on Windows, a socket file elsewhere."""
    override = os.environ.get("HUGINN_RELAY_ADDRESS")
    if override:
        return override
    if sys.platform == "win32":
        return rf"\\.\pipe\huginn-relay-{getpass.getuser()}"
    return str(state_dir() / "relay.sock")


def relay_family() -> str:
    return "AF_PIPE" if sys.platform == "win32" else "AF_UNIX"


def write_secret(name: str) -> Path:
    """Generate a new secret and store it, replacing any earlier one."""
    path = ensure_state_dir() / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(secrets.token_urlsafe(32))
    return path


def ensure_secret(name: str) -> Path:
    path = state_dir() / name
    if not path.exists():
        write_secret(name)
    return path


def read_secret(name: str) -> str:
    return (state_dir() / name).read_text(encoding="ascii").strip()


@dataclass
class Config:
    port: int = DEFAULT_PORT
    adapters: dict = field(default_factory=dict)

    def adapter_enabled(self, name: str) -> bool:
        return bool(self.adapters.get(name, {}).get("enabled", True))


def load_config() -> Config:
    path = state_dir() / "config.toml"
    if not path.exists():
        return Config()
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    return Config(port=int(raw.get("port", DEFAULT_PORT)), adapters=raw.get("adapters", {}))
