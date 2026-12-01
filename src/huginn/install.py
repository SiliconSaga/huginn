"""`huginn install` and `huginn uninstall`: tokens, the relay secret, and the relay's registration.

Thunderbird finds a native-messaging program through a small manifest file. On
Windows the manifest's location is a value in the current user's registry; on
Linux the manifest sits in a fixed directory in the home folder. Thunderbird
shares both locations with Firefox. Nothing here needs administrator rights.
"""

import json
import sys
from pathlib import Path

from huginn import state
from huginn.google import CLIENT_FILE, TOKEN_FILE

RELAY_NAME = "huginn_relay"
# An extension id has the form of an email address but is only a name.
MUNINN_ID = "muninn@siliconsaga.net"
WINDOWS_KEY = rf"Software\Mozilla\NativeMessagingHosts\{RELAY_NAME}"


def linux_manifest_dir() -> Path:
    return Path.home() / ".mozilla" / "native-messaging-hosts"


def launcher_text(python: str) -> str:
    if sys.platform == "win32":
        return f'@echo off\r\n"{python}" -m huginn.relay\r\n'
    return f'#!/bin/sh\nexec "{python}" -m huginn.relay\n'


def manifest(launcher: Path) -> dict:
    return {
        "name": RELAY_NAME,
        "description": "Connects the Muninn extension to the running Huginn service",
        "path": str(launcher),
        "type": "stdio",
        "allowed_extensions": [MUNINN_ID],
    }


# Every setting is commented out, so the file changes nothing until edited.
STARTER_CONFIG = """\
# Huginn's settings. Restart `huginn serve` after changing this file.
# To use a setting, remove the "# " in front of its lines.

# The port the service listens on, on this machine only.
# port = 47631

# The task lists agents may change, by title or id. Every other list can be
# read but not changed.
# [adapters.tasks]
# write_lists = ["Agent test"]
"""


def install(python: str | None = None) -> list[str]:
    """Do the whole install and return a line per thing done."""
    done = []
    home = state.ensure_state_dir()
    # Before any secret is written: nothing goes into a folder others can read.
    state.make_private(home)
    done.append(f"private   {home}")
    for name in (state.READ_TOKEN, state.WRITE_TOKEN, state.RELAY_SECRET):
        kept = (home / name).exists() and (home / name).read_text(encoding="utf-8").strip()
        if kept:
            done.append(f"kept      {home / name}")
        else:
            state.write_secret(name)
            done.append(f"generated {home / name}")

    config = home / state.CONFIG_FILE
    if config.exists():
        done.append(f"kept      {config}")
    else:
        config.write_text(STARTER_CONFIG, encoding="utf-8")
        done.append(f"wrote     {config}")

    windows = sys.platform == "win32"
    launcher = home / ("huginn-relay.bat" if windows else "huginn-relay.sh")
    launcher.write_text(launcher_text(python or sys.executable), encoding="utf-8", newline="")
    if not windows:
        launcher.chmod(0o700)
    done.append(f"wrote     {launcher}")

    manifest_dir = home if windows else linux_manifest_dir()
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = manifest_dir / f"{RELAY_NAME}.json"
    manifest_path.write_text(json.dumps(manifest(launcher), indent=2), encoding="utf-8")
    done.append(f"wrote     {manifest_path}")

    if windows:
        _set_registry(str(manifest_path))
        done.append(rf"set       HKCU\{WINDOWS_KEY}")
    return done


def uninstall() -> list[str]:
    """Remove the registration, the launcher, the secrets and the Google sign-in.

    Logs and the journal stay.
    """
    done = []
    home = state.state_dir()
    windows = sys.platform == "win32"
    if windows and _delete_registry():
        done.append(rf"removed   HKCU\{WINDOWS_KEY}")
    manifest_dir = home if windows else linux_manifest_dir()
    targets = [
        manifest_dir / f"{RELAY_NAME}.json",
        home / ("huginn-relay.bat" if windows else "huginn-relay.sh"),
        home / state.READ_TOKEN,
        home / state.WRITE_TOKEN,
        home / state.RELAY_SECRET,
        # The Google sign-in is a secret too: it keeps working until withdrawn.
        home / CLIENT_FILE,
        home / TOKEN_FILE,
    ]
    for path in targets:
        if path.exists():
            path.unlink()
            done.append(f"removed   {path}")
    return done


def _set_registry(manifest_path: str) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, WINDOWS_KEY) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, manifest_path)


def _delete_registry() -> bool:
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, WINDOWS_KEY)
    except FileNotFoundError:
        return False
    return True
