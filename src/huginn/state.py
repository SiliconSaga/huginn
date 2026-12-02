"""Where Huginn keeps its files, and how it reads and writes its secrets.

Everything lives in one directory that only the user's account can read. On
Windows that is a folder under %LOCALAPPDATA%, which inherits a private
access list; elsewhere the directory is created with mode 0700 and each secret
with mode 0600.
"""

import getpass
import os
import re
import secrets
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PORT = 47631
CONFIG_FILE = "config.toml"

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


# Windows' two-letter names for well-known accounts and groups, as they appear
# in a saved access list.
WELL_KNOWN_SIDS = {
    "WD": "S-1-1-0",  # Everyone
    "CO": "S-1-3-0",  # Creator Owner
    "CG": "S-1-3-1",  # Creator Group
    "OW": "S-1-3-4",  # Owner Rights
    "NU": "S-1-5-2",  # Network
    "IU": "S-1-5-4",  # Interactive
    "SU": "S-1-5-6",  # Service
    "AN": "S-1-5-7",  # Anonymous
    "AU": "S-1-5-11",  # Authenticated Users
    "RC": "S-1-5-12",  # Restricted Code
    "SY": "S-1-5-18",  # Local System
    "LS": "S-1-5-19",  # Local Service
    "NS": "S-1-5-20",  # Network Service
    "BA": "S-1-5-32-544",  # Administrators
    "BU": "S-1-5-32-545",  # Users
    "BG": "S-1-5-32-546",  # Guests
    "PU": "S-1-5-32-547",  # Power Users
    "BO": "S-1-5-32-551",  # Backup Operators
    "RD": "S-1-5-32-555",  # Remote Desktop Users
    "AC": "S-1-15-2-1",  # All Application Packages
}


def make_private(path: Path) -> None:
    """Make a directory readable by the user's account only, or raise OSError.

    The default location on Windows already is; this matters when HUGINN_HOME
    points somewhere that inherits a wider access list.
    """
    if sys.platform != "win32":
        path.chmod(0o700)
        return
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    icacls = str(system32 / "icacls.exe")
    failure = OSError(f"could not restrict access to {path}")

    def run(*args: str) -> str:
        done = subprocess.run(args, capture_output=True, check=False)  # noqa: S603 - fixed programs
        if done.returncode != 0:
            raise failure
        return done.stdout.decode("utf-8", errors="replace")

    # The account's identifier, which reads the same in every display language.
    sid = run(str(system32 / "whoami.exe"), "/user", "/fo", "csv", "/nh").strip()
    sid = sid.rsplit(",", 1)[-1].strip('"')
    if not sid.startswith("S-1-"):
        raise failure

    def entries() -> tuple[str, list[list[str]]]:
        """The folder's access list in Windows' own notation, the same in every language."""
        with tempfile.TemporaryDirectory() as scratch:
            saved = Path(scratch) / "acl"
            run(icacls, str(path), "/save", str(saved))
            lines = saved.read_bytes().decode("utf-16-le").splitlines()
        text = lines[1].strip() if len(lines) > 1 else ""
        return text, [entry.split(";") for entry in re.findall(r"\(([^)]*)\)", text)]

    # Stop inheriting from above, and give this account full control of the
    # folder and everything in it.
    run(icacls, str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F")
    # Take away every entry that names anyone else.
    for other in {entry[-1] for entry in entries()[1]} - {sid}:
        # The notation abbreviates well-known groups; one it uses that is not in
        # the table stops the install rather than being left in place.
        other = other if other.startswith("S-1-") else WELL_KNOWN_SIDS.get(other)
        if other is None:
            raise failure
        run(icacls, str(path), "/remove", f"*{other}")
    # Then read it back; a command that reports success is not proof.
    text, left = entries()
    owner_only = left and all(entry[0] == "A" and entry[-1] == sid for entry in left)
    if not text.startswith("D:P") or not owner_only:
        raise failure


def write_private(name: str, text: str, home: Path | None = None) -> Path:
    """Store text in a file only the user's account can read, replacing any earlier one.

    The text is written to a temporary file and moved into place, so a write
    that is cut short never leaves an empty or partial file under the real name.
    """
    path = (home or ensure_state_dir()) / name
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)
    return path


def write_secret(name: str) -> Path:
    """Generate a new secret and store it, replacing any earlier one."""
    return write_private(name, secrets.token_urlsafe(32))


def ensure_secret(name: str) -> Path:
    path = state_dir() / name
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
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
    path = state_dir() / CONFIG_FILE
    if not path.exists():
        return Config()
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    return Config(port=int(raw.get("port", DEFAULT_PORT)), adapters=raw.get("adapters", {}))
