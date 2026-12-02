import json
import sys

import pytest

from huginn import install, state
from huginn.google import CLIENT_FILE, TOKEN_FILE
from huginn.journal import JsonLines


@pytest.fixture
def clean_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HUGINN_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(install, "linux_manifest_dir", lambda: tmp_path / "hosts")
    registry = {}
    monkeypatch.setattr(install, "_set_registry", lambda path: registry.update(path=path))
    monkeypatch.setattr(install, "_delete_registry", lambda: registry.pop("path", None) is not None)
    return tmp_path, registry


def manifest_path(tmp_path):
    folder = tmp_path / "state" if sys.platform == "win32" else tmp_path / "hosts"
    return folder / "huginn_relay.json"


def test_install_writes_secrets_and_a_manifest_only_muninn_may_use(clean_home):
    tmp_path, registry = clean_home
    install.install(python="/usr/bin/python3")
    for name in (state.READ_TOKEN, state.WRITE_TOKEN, state.RELAY_SECRET):
        assert len(state.read_secret(name)) >= 32
    manifest = json.loads(manifest_path(tmp_path).read_text())
    assert manifest["name"] == "huginn_relay"
    assert manifest["type"] == "stdio"
    assert manifest["allowed_extensions"] == ["muninn@siliconsaga.net"]
    launcher = (tmp_path / "state" / manifest["path"]).read_text()
    assert '"/usr/bin/python3" -m huginn.relay' in launcher
    if sys.platform == "win32":
        assert registry["path"] == str(manifest_path(tmp_path))


def test_installing_again_keeps_the_tokens(clean_home):
    install.install()
    before = state.read_secret(state.READ_TOKEN)
    install.install()
    assert state.read_secret(state.READ_TOKEN) == before


def test_install_leaves_a_settings_file_that_changes_nothing_and_keeps_an_edited_one(clean_home):
    install.install()
    path = state.state_dir() / state.CONFIG_FILE
    assert "write_lists" in path.read_text()
    assert state.load_config() == state.Config()
    path.write_text('[adapters.tasks]\nwrite_lists = ["Mine"]\n')
    install.install()
    assert state.load_config().adapters == {"tasks": {"write_lists": ["Mine"]}}


def test_uninstall_removes_secrets_and_registration_but_keeps_logs(clean_home):
    tmp_path, registry = clean_home
    install.install()
    JsonLines(state.state_dir() / "audit.jsonl").append({"result": "denied"})
    for name in (CLIENT_FILE, TOKEN_FILE):
        state.write_private(name, "{}")
    install.uninstall()
    assert not manifest_path(tmp_path).exists()
    assert not (state.state_dir() / state.WRITE_TOKEN).exists()
    assert not (state.state_dir() / CLIENT_FILE).exists()
    assert not (state.state_dir() / TOKEN_FILE).exists()
    assert (state.state_dir() / "audit.jsonl").exists()
    assert "path" not in registry


def test_json_lines_numbering_survives_a_restart(tmp_path):
    first = JsonLines(tmp_path / "log.jsonl")
    first.append({"kind": "a"})
    first.append({"kind": "b"})
    second = JsonLines(tmp_path / "log.jsonl")
    assert second.last_number == 2
    assert second.append({"kind": "c"})["n"] == 3
    assert [entry["kind"] for entry in second.after(1, 10)] == ["b", "c"]
