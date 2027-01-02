from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import tomlkit
import yaml

import lib.xpx.accounts.agy_login as agy_login
from lib.common.errors import SwitchError
from lib.xpx.adapters import agy as agy_adapter_mod
from lib.xpx.adapters.agy import (
    AGY_FORCE_FILE_ENV,
    AGY_KEYCHAIN_ACCOUNT_LEGACY,
    AGY_KEYCHAIN_ACCOUNT_UNIFIED,
    AGY_KEYCHAIN_SERVICE,
    GO_KEYRING_B64_PREFIX,
    AgyAdapter,
)
from lib.xpx.adapters.base import (
    MergedProviderSpec,
    cleanup_ephemeral_dir,
    symlink_dir_entries,
)
from lib.xpx.adapters.claude import ClaudeAdapter
from lib.xpx.adapters.codex import CodexAdapter
from lib.xpx.adapters.cursor import CursorAdapter
from lib.xpx.adapters.opencode import OpenCodeAdapter
from lib.xpx.adapters.pi import PiAdapter
from lib.xpx.adapters.registry import get_adapter, get_all_adapters
from lib.xpx.store.account_store import AccountSpec


def test_codex_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    monkeypatch.setattr("shutil.which", lambda _: None)
    adapter = CodexAdapter(home=codex_home)
    assert adapter.name == "codex"
    assert not adapter.detect()

    spec = MergedProviderSpec(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-codex-test",
        protocol="openai",
        model="deepseek-reasoner",
        headers={"x-user": "dev1"},
        fast=True,
        wire_api="chat",
        web_search=True,
    )
    adapter.apply(spec)

    assert adapter.detect()
    status = adapter.get_status()
    assert status.installed is True
    assert status.active_type == "provider"
    assert status.active_name == "deepseek"
    assert status.active_model == "deepseek-reasoner"
    assert status.extra_summary == "fast"

    # Verify TOML content
    doc = tomlkit.parse((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert doc["model_provider"] == "xpx"
    assert doc["model"] == "deepseek-reasoner"
    assert doc["service_tier"] == "priority"
    assert doc["web_search"] == "live"
    assert doc["model_catalog_json"] == str(codex_home / "models.json")
    pv_entry = doc["model_providers"]["xpx"]
    assert pv_entry["name"] == "deepseek"
    assert pv_entry["base_url"] == "https://api.deepseek.com/v1"
    assert pv_entry["wire_api"] == "chat"
    assert pv_entry["http_headers"]["x-user"] == "dev1"

    # Verify models.json
    assert (codex_home / "models.json").is_file()
    models_data = json.loads((codex_home / "models.json").read_text(encoding="utf-8"))
    assert "models" in models_data
    slugs = {m["slug"] for m in models_data["models"]}
    assert "deepseek-reasoner" in slugs

    # Verify auth
    auth = json.loads((codex_home / "auth.json").read_text(encoding="utf-8"))
    assert auth["OPENAI_API_KEY"] == "sk-codex-test"

    # Reset
    adapter.clear()
    cleared_doc = tomlkit.parse(
        (codex_home / "config.toml").read_text(encoding="utf-8")
    )
    assert cleared_doc["model_provider"] == "openai"
    assert "service_tier" not in cleared_doc
    assert "model_catalog_json" not in cleared_doc
    assert not (codex_home / "models.json").is_file()


def test_codex_catalog_retention_and_refresh(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True)
    # Pre-existing config with previous session model
    (codex_home / "config.toml").write_text(
        'model = "gpt-5.6-luna"\nmodel_provider = "openai"\n', encoding="utf-8"
    )

    adapter = CodexAdapter(home=codex_home)
    spec = MergedProviderSpec(
        name="cistern",
        base_url="http://127.0.0.1:4000/v1",
        api_key="sk-test",
        protocol="openai",
        model="deepseek-v4-flash",
    )
    adapter.apply(spec)

    # Both previous session model and applied model must exist in models.json
    assert (codex_home / "models.json").is_file()
    models_data = json.loads((codex_home / "models.json").read_text(encoding="utf-8"))
    slugs = {m["slug"] for m in models_data["models"]}
    assert "deepseek-v4-flash" in slugs
    assert "gpt-5.6-luna" in slugs

    # Verify refresh_catalog
    assert adapter.refresh_catalog("cistern") is True
    assert adapter.refresh_catalog("other_provider") is False


def test_codex_runtime_key_is_fixed_across_provider_switches(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'model = "gpt-5.6-luna"\n'
        'model_provider = "legacy"\n'
        "\n"
        "[model_providers.legacy]\n"
        'name = "legacy"\n'
        'base_url = "https://legacy.example/v1"\n'
        'wire_api = "responses"\n'
        "requires_openai_auth = true\n",
        encoding="utf-8",
    )
    adapter = CodexAdapter(home=codex_home)

    first = MergedProviderSpec(
        name="fastai",
        base_url="https://fastai.example/v1",
        api_key="sk-fastai",
        protocol="openai",
        model="gpt-6.1-sol",
    )
    adapter.apply(first)

    doc = tomlkit.parse((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert doc["model_provider"] == "xpx"
    block = doc["model_providers"]["xpx"]
    assert block["name"] == "fastai"
    assert block["base_url"] == "https://fastai.example/v1"
    # Historical provider tables are preserved, never rewritten or removed.
    assert doc["model_providers"]["legacy"]["base_url"] == "https://legacy.example/v1"
    assert adapter.get_status().active_name == "fastai"

    second = MergedProviderSpec(
        name="cistern",
        base_url="https://cistern.example/v1",
        api_key="sk-cistern",
        protocol="openai",
        model="deepseek-v4-flash",
    )
    adapter.apply(second)

    doc = tomlkit.parse((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert doc["model_provider"] == "xpx"
    block = doc["model_providers"]["xpx"]
    assert block["name"] == "cistern"
    assert block["base_url"] == "https://cistern.example/v1"
    assert adapter.get_status().active_name == "cistern"
    assert adapter.refresh_catalog("cistern") is True
    assert adapter.refresh_catalog("fastai") is False

    # Session storage is Codex-owned and must never be touched by apply.
    assert not (codex_home / "state_5.sqlite").exists()
    assert not (codex_home / "sessions").exists()


def test_codex_legacy_provider_key_still_readable(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'model = "gpt-5.6-luna"\n'
        'model_provider = "legacy"\n'
        "\n"
        "[model_providers.legacy]\n"
        'name = "legacy"\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        'wire_api = "responses"\n'
        "requires_openai_auth = true\n",
        encoding="utf-8",
    )

    adapter = CodexAdapter(home=codex_home)
    assert adapter.get_status().active_name == "legacy"
    assert adapter.refresh_catalog("legacy") is True
    assert adapter.refresh_catalog("other") is False


def test_opencode_adapter(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config" / "opencode"
    data_dir = tmp_path / "data" / "opencode"
    adapter = OpenCodeAdapter(config_dir=cfg_dir, data_dir=data_dir)
    assert adapter.name == "opencode"

    spec = MergedProviderSpec(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
        protocol="openai",
        model="anthropic/claude-3.7-sonnet",
        headers={"HTTP-Referer": "https://example.com"},
    )
    adapter.apply(spec)

    status = adapter.get_status()
    assert status.installed is True
    assert status.active_type == "provider"
    assert status.active_name == "openrouter"
    assert status.active_model == "anthropic/claude-3.7-sonnet"

    cfg_data = json.loads((cfg_dir / "opencode.json").read_text(encoding="utf-8"))
    assert "openrouter" in cfg_data["provider"]
    prov = cfg_data["provider"]["openrouter"]
    assert prov["options"]["baseURL"] == "https://openrouter.ai/api/v1"
    assert prov["options"]["apiKey"] == "sk-or-test"
    assert cfg_data["model"] == "openrouter/anthropic/claude-3.7-sonnet"
    assert "anthropic/claude-3.7-sonnet" in prov["models"]

    # Verify models.json
    assert (cfg_dir / "models.json").is_file()
    models_json = json.loads((cfg_dir / "models.json").read_text(encoding="utf-8"))
    assert models_json["provider"] == "openrouter"
    model_ids = {m["id"] for m in models_json["models"]}
    assert "anthropic/claude-3.7-sonnet" in model_ids

    adapter.clear()
    cleared_cfg = json.loads((cfg_dir / "opencode.json").read_text(encoding="utf-8"))
    assert "model" not in cleared_cfg
    assert not (cfg_dir / "models.json").is_file()


def test_opencode_catalog_retention_and_refresh(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config" / "opencode"
    data_dir = tmp_path / "data" / "opencode"
    cfg_dir.mkdir(parents=True)
    # Pre-existing config with previous session model
    (cfg_dir / "opencode.json").write_text(
        json.dumps(
            {
                "provider": {
                    "cistern": {
                        "options": {"baseURL": "http://127.0.0.1:4000/v1"},
                    }
                },
                "model": "cistern/gpt-5.6-luna",
            }
        ),
        encoding="utf-8",
    )

    adapter = OpenCodeAdapter(config_dir=cfg_dir, data_dir=data_dir)
    spec = MergedProviderSpec(
        name="cistern",
        base_url="http://127.0.0.1:4000/v1",
        api_key="sk-test",
        protocol="openai",
        model="deepseek-v4-flash",
    )
    adapter.apply(spec)

    # Both previous session model and applied model must exist in models
    cfg_data = json.loads((cfg_dir / "opencode.json").read_text(encoding="utf-8"))
    models_dict = cfg_data["provider"]["cistern"]["models"]
    assert "deepseek-v4-flash" in models_dict
    assert "gpt-5.6-luna" in models_dict

    assert (cfg_dir / "models.json").is_file()
    models_json = json.loads((cfg_dir / "models.json").read_text(encoding="utf-8"))
    slugs = {m["id"] for m in models_json["models"]}
    assert "deepseek-v4-flash" in slugs
    assert "gpt-5.6-luna" in slugs

    # Verify refresh_catalog
    assert adapter.refresh_catalog("cistern") is True
    assert adapter.refresh_catalog("other_provider") is False


def test_cursor_adapter(tmp_path: Path) -> None:
    db_file = tmp_path / "state.vscdb"
    adapter = CursorAdapter(db_path_override=db_file)
    assert adapter.name == "cursor"

    spec = MergedProviderSpec(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-cursor-test",
        protocol="openai",
        model="deepseek-chat",
    )
    adapter.apply(spec)

    assert db_file.is_file()
    con = sqlite3.connect(str(db_file))
    try:
        rows = dict(con.execute("SELECT key, value FROM ItemTable").fetchall())
    finally:
        con.close()

    assert "applicationUser" in rows
    app_user = json.loads(rows["applicationUser"])
    assert app_user["openAIBaseUrl"] == "https://api.deepseek.com/v1"
    assert app_user["xpxProviderName"] == "deepseek"
    assert "secret://cursorAuth/openAIKey" in rows

    # Verify catalog models emitted into availableDefaultModels2
    catalog = app_user.get("availableDefaultModels2", [])
    catalog_names = {m.get("serverModelName") for m in catalog}
    assert "deepseek-chat" in catalog_names

    # Verify multi-surface model config
    composer = app_user["aiSettings"]["modelConfig"]["composer"]
    assert composer["modelName"] == "deepseek-chat"
    cmdk = app_user["aiSettings"]["modelConfig"]["cmd-k"]
    assert cmdk["modelName"] == "deepseek-chat"

    status = adapter.get_status()
    assert status.installed is True
    assert status.active_type == "provider"
    assert status.active_name == "deepseek"

    # Verify refresh_catalog
    assert adapter.refresh_catalog("deepseek") is True
    assert adapter.refresh_catalog("other_provider") is False

    adapter.clear()
    con = sqlite3.connect(str(db_file))
    try:
        rows = dict(con.execute("SELECT key, value FROM ItemTable").fetchall())
    finally:
        con.close()
    app_user = json.loads(rows["applicationUser"])
    assert "openAIBaseUrl" not in app_user
    assert "xpxProviderName" not in app_user
    assert "secret://cursorAuth/openAIKey" not in rows


def test_claude_adapter(tmp_path: Path) -> None:
    settings_file = tmp_path / "claude" / "settings.json"
    adapter = ClaudeAdapter(settings_path=settings_file)
    assert adapter.name == "claude"

    spec = MergedProviderSpec(
        name="claude-custom",
        base_url="https://proxy.example.com/v1",
        api_key="sk-ant-test",
        protocol="anthropic",
        model="claude-3-7-sonnet-20250219",
    )
    adapter.apply(spec)

    assert settings_file.is_file()
    data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert data["env"]["ANTHROPIC_BASE_URL"] == "https://proxy.example.com"
    assert data["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-ant-test"
    assert data["env"]["ANTHROPIC_API_KEY"] == "sk-ant-test"
    assert data["env"]["XPX_PROVIDER_NAME"] == "claude-custom"
    assert data["env"]["ANTHROPIC_MODEL"] == "claude-3-7-sonnet-20250219"
    assert data["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-3-7-sonnet-20250219"

    status = adapter.get_status()
    assert status.installed is True
    assert status.active_type == "provider"
    assert status.active_name == "claude-custom"

    # Verify refresh_catalog
    assert adapter.refresh_catalog("other_provider") is False

    adapter.clear()
    cleared = json.loads(settings_file.read_text(encoding="utf-8"))
    assert "ANTHROPIC_BASE_URL" not in cleared["env"]
    assert "XPX_PROVIDER_NAME" not in cleared["env"]


def test_agy_adapter(tmp_path: Path) -> None:
    cli_dir = tmp_path / "antigravity-cli"
    adapter = AgyAdapter(cli_dir=cli_dir)
    assert adapter.name == "agy"

    # Generic apply must be rejected
    spec = MergedProviderSpec(
        name="openai",
        base_url="https://api.openai.com/v1",
        api_key="sk-test",
    )
    with pytest.raises(SwitchError) as excinfo:
        adapter.apply(spec)
    assert "Antigravity uses Google OAuth accounts" in str(excinfo.value)

    # Account apply
    acc = AccountSpec(
        target="agy",
        name="personal",
        account_type="google-oauth",
        token_data={"access_token": "ya29.secret-token"},
    )
    adapter.apply_account(acc)
    token_file = cli_dir / "antigravity-oauth-token"
    unified_file = cli_dir / "antigravity-oauth-token-unified"
    assert token_file.is_file()
    assert unified_file.is_file()
    for path in (
        token_file,
        unified_file,
        cli_dir / "jetski-standalone-oauth-token",
        cli_dir / "jetski-standalone-oauth-token-unified",
    ):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["token"]["access_token"] == "ya29.secret-token"
        assert data["auth_method"] == "consumer"

    status = adapter.get_status()
    assert status.installed is True
    assert status.active_type == "account"

    adapter.clear()
    assert not token_file.exists()
    assert not unified_file.exists()


def _fake_jwt(email: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode("ascii")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"email": email}).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    return f"{header}.{payload}.sig"


def test_agy_macos_keychain_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("AGY_CLI_DIR", raising=False)
    monkeypatch.delenv("AGY_HOME", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", lambda _: None)

    keychain: dict[tuple[str, str], str] = {
        (AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_UNIFIED): (
            GO_KEYRING_B64_PREFIX
            + base64.b64encode(b'{"token":{"access_token":"old"}}').decode("ascii")
        )
    }
    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        capture_output: bool = False,
        text: bool = False,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[:2] == ["security", "find-generic-password"]:
            svc = cmd[cmd.index("-s") + 1]
            acct = cmd[cmd.index("-a") + 1]
            val = keychain.get((svc, acct))
            if val is None:
                return subprocess.CompletedProcess(cmd, 44, "", "not found")
            return subprocess.CompletedProcess(cmd, 0, val + "\n", "")
        if cmd[:2] == ["security", "delete-generic-password"]:
            svc = cmd[cmd.index("-s") + 1]
            acct = cmd[cmd.index("-a") + 1]
            if (svc, acct) in keychain:
                keychain.pop((svc, acct))
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 44, "", "not found")
        if cmd[:2] == ["security", "-i"]:
            assert input is not None
            parts = shlex.split(input.strip())
            svc = parts[parts.index("-s") + 1]
            acct = parts[parts.index("-a") + 1]
            secret = parts[parts.index("-w") + 1]
            keychain[(svc, acct)] = secret
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    adapter = AgyAdapter()

    # 1. Flat token is upgraded to unified JSON and stored under legacy item
    flat_acc = AccountSpec(
        target="agy",
        name="flat",
        account_type="google-oauth",
        token_data={
            "access_token": "tok-flat",
            "id_token": _fake_jwt("flat@example.com"),
        },
    )
    adapter.apply_account(flat_acc)
    assert (AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_UNIFIED) not in keychain
    raw_legacy = keychain[(AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_LEGACY)]
    assert raw_legacy.startswith(GO_KEYRING_B64_PREFIX)
    decoded_legacy = json.loads(
        base64.b64decode(raw_legacy[len(GO_KEYRING_B64_PREFIX) :]).decode("utf-8")
    )
    assert decoded_legacy["token"]["access_token"] == "tok-flat"
    assert decoded_legacy["auth_method"] == "consumer"
    assert decoded_legacy["id_token_email"] == "flat@example.com"

    # 2. Unified token writes unified keychain item, deletes legacy, writes both files
    uni_acc = AccountSpec(
        target="agy",
        name="unified",
        account_type="google-oauth",
        token_data={
            "token": {
                "access_token": "tok-uni",
                "id_token": _fake_jwt("uni@example.com"),
            },
            "auth_method": "oauth",
            "scope_set": "standard",
        },
    )
    adapter.apply_account(uni_acc)
    assert (AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_LEGACY) not in keychain
    assert (AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_UNIFIED) in keychain
    assert adapter.unified_token_path.is_file()
    assert adapter.token_path.is_file()
    token_file_data = json.loads(adapter.token_path.read_text(encoding="utf-8"))
    assert token_file_data["token"]["access_token"] == "tok-uni"
    assert token_file_data["id_token_email"] == "uni@example.com"
    assert token_file_data["auth_method"] == "oauth"

    # 3. Status and read_active_token read from macOS Keychain and extract nested email
    status = adapter.get_status()
    assert status.active_type == "account"
    assert status.active_name == "uni@example.com"
    expected_source = (
        f"macOS Keychain ({AGY_KEYCHAIN_SERVICE}/{AGY_KEYCHAIN_ACCOUNT_UNIFIED})"
    )
    assert status.config_path == expected_source

    # 4. clear() deletes both keychain entries and token files
    adapter.clear()
    assert keychain == {}
    assert not adapter.unified_token_path.exists()
    assert not adapter.token_path.exists()

    # 5. Explicit cli_dir skips macOS Keychain calls
    calls.clear()
    isolated = AgyAdapter(cli_dir=tmp_path / "custom-agy")
    isolated.apply_account(uni_acc)
    assert isolated.get_status().active_name == "uni@example.com"
    isolated.clear()
    assert [c for c in calls if c[0] == "security"] == []


def test_agy_windows_keyring_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("AGY_CLI_DIR", raising=False)
    monkeypatch.delenv("AGY_HOME", raising=False)
    monkeypatch.delenv(AGY_FORCE_FILE_ENV, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda _: None)

    store: dict[tuple[str, str], dict[str, Any]] = {}

    def fake_read(service: str, account: str) -> dict[str, Any] | None:
        value = store.get((service, account))
        return dict(value) if value is not None else None

    def fake_write(service: str, account: str, payload: bytes) -> bool:
        store[(service, account)] = json.loads(payload.decode("utf-8"))
        return True

    def fake_delete(service: str, account: str) -> None:
        store.pop((service, account), None)

    monkeypatch.setattr(agy_adapter_mod, "_windows_keyring_read", fake_read)
    monkeypatch.setattr(agy_adapter_mod, "_windows_keyring_write", fake_write)
    monkeypatch.setattr(agy_adapter_mod, "_windows_keyring_delete", fake_delete)

    adapter = AgyAdapter()
    uni_acc = AccountSpec(
        target="agy",
        name="unified",
        account_type="google-oauth",
        token_data={
            "token": {"access_token": "tok-win", "expiry": "2099-01-01T00:00:00Z"},
            "id_token": _fake_jwt("win@example.com"),
            "auth_method": "consumer",
        },
        metadata={"email": "win@example.com"},
    )
    adapter.apply_account(uni_acc)

    active = store[(AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_LEGACY)]
    assert active["token"]["access_token"] == "tok-win"
    assert active["auth_method"] == "consumer"
    assert active["id_token_email"] == "win@example.com"
    assert (AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_UNIFIED) not in store
    file_data = json.loads(adapter.token_path.read_text(encoding="utf-8"))
    assert file_data["token"]["access_token"] == "tok-win"

    status = adapter.get_status()
    assert status.active_name == "win@example.com"
    assert status.config_path == (
        f"Windows Credential Manager ({AGY_KEYCHAIN_SERVICE}:"
        f"{AGY_KEYCHAIN_ACCOUNT_LEGACY})"
    )

    adapter.clear()
    assert store == {}
    assert not adapter.token_path.exists()


def test_symlink_dir_entries_no_self_copy_or_dir_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    (src / "AppData" / "Local" / "Temp").mkdir(parents=True)
    (src / "docs").mkdir()
    (src / "docs" / "keep.txt").write_text("keep", encoding="utf-8")
    (src / "file.txt").write_text("data", encoding="utf-8")
    dst = src / "AppData" / "Local" / "Temp" / "xpx-run-agy-1"
    dst.mkdir()

    def boom(self: Path, target: Any, target_is_directory: bool = False) -> None:
        raise OSError("symlink denied")

    monkeypatch.setattr(Path, "symlink_to", boom)
    monkeypatch.setattr(sys, "platform", "linux")

    no_dir_copy = tmp_path / "no-dir-copy"
    no_dir_copy.mkdir()
    symlink_dir_entries(src, no_dir_copy, allow_dir_copy=False)
    assert (no_dir_copy / "file.txt").read_text(encoding="utf-8") == "data"
    assert not (no_dir_copy / "docs").exists()
    # dst is inside src/AppData, so the self-containing directory is skipped.
    symlink_dir_entries(src, dst)
    assert not (dst / "AppData").exists()
    assert (dst / "docs" / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (dst / "file.txt").read_text(encoding="utf-8") == "data"
    (dst / "docs" / "self.txt").write_text("self", encoding="utf-8")
    symlink_dir_entries(src, dst)
    assert (dst / "docs" / "self.txt").read_text(encoding="utf-8") == "self"


def test_symlink_dir_entries_uses_windows_junction_and_hardlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    (src / "folder").mkdir(parents=True)
    (src / "file.txt").write_text("data", encoding="utf-8")
    dst = tmp_path / "dst"
    dst.mkdir()
    junctions: list[tuple[str, str]] = []
    links: list[tuple[str, str]] = []

    def boom(self: Path, target: Any, target_is_directory: bool = False) -> None:
        raise OSError("symlink denied")

    def fake_junction(source: str, target: str) -> None:
        junctions.append((source, target))

    def fake_link(source: Any, target: Any) -> None:
        links.append((str(source), str(target)))

    monkeypatch.setattr(Path, "symlink_to", boom)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(
        sys.modules,
        "_winapi",
        SimpleNamespace(CreateJunction=fake_junction),
    )
    monkeypatch.setattr(os, "link", fake_link)
    symlink_dir_entries(src, dst)
    assert junctions == [
        (os.path.abspath(src / "folder"), os.path.abspath(dst / "folder"))
    ]
    assert links == [(str(src / "file.txt"), str(dst / "file.txt"))]


def test_cleanup_ephemeral_dir_does_not_follow_windows_junctions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep.txt").write_text("keep", encoding="utf-8")
    tmp_home = tmp_path / "tmp-home"
    tmp_home.mkdir()
    junction = tmp_home / "linked"
    junction.mkdir()

    tmp_home2 = tmp_path / "tmp-home-non-empty"
    tmp_home2.mkdir()
    linked2 = tmp_home2 / "linked"
    linked2.mkdir()
    (linked2 / "keep.txt").write_text("keep", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        os.path,
        "isjunction",
        lambda p: Path(p) in (junction, linked2),
        raising=False,
    )
    cleanup_ephemeral_dir(tmp_home)
    assert not tmp_home.exists()
    assert (real / "keep.txt").read_text(encoding="utf-8") == "keep"

    cleanup_ephemeral_dir(tmp_home2)
    assert (linked2 / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_agy_login_forces_file_storage_and_reads_unified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/local/bin/agy" if name == "agy" else None,
    )

    captured_env: dict[str, str] = {}

    def fake_run(
        cmd: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert env is not None
        captured_env.update(env)
        cli_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True, exist_ok=True)
        (cli_dir / "antigravity-oauth-token-unified").write_text(
            json.dumps({"token": {"access_token": "tok-new"}, "auth_method": "oauth"}),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    token = agy_login.login()
    assert captured_env[AGY_FORCE_FILE_ENV] == "1"
    assert token["token"]["access_token"] == "tok-new"


def test_pi_adapter(tmp_path: Path) -> None:
    cfg_file = tmp_path / ".pi" / "config.yaml"
    adapter = PiAdapter(config_path=cfg_file)
    assert adapter.name == "pi"

    spec = MergedProviderSpec(
        name="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-pi-test",
        protocol="openai",
        model="Qwen/Qwen2.5-Coder-32B-Instruct",
        options={"temperature": 0.2},
    )
    adapter.apply(spec)

    assert cfg_file.is_file()
    data = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert data["model_provider"]["name"] == "siliconflow"
    assert data["model_provider"]["api_base"] == "https://api.siliconflow.cn/v1"
    assert data["model_provider"]["api_key"] == "sk-pi-test"
    assert data["model_provider"]["model"] == "Qwen/Qwen2.5-Coder-32B-Instruct"
    assert data["model_provider"]["options"] == {"temperature": 0.2}

    status = adapter.get_status()
    assert status.installed is True
    assert status.active_type == "provider"
    assert status.active_name == "siliconflow"

    # Verify settings.json and auth.json in ~/.pi/agent/
    settings_file = tmp_path / ".pi" / "agent" / "settings.json"
    auth_file = tmp_path / ".pi" / "agent" / "auth.json"
    assert settings_file.is_file()
    assert auth_file.is_file()
    st_data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert st_data["defaultProvider"] == "siliconflow"
    assert st_data["defaultModel"] == "Qwen/Qwen2.5-Coder-32B-Instruct"
    auth_data = json.loads(auth_file.read_text(encoding="utf-8"))
    assert auth_data["siliconflow"]["type"] == "api_key"
    assert auth_data["siliconflow"]["key"] == "sk-pi-test"

    # Verify models.json in ~/.pi/agent/
    models_file = tmp_path / ".pi" / "agent" / "models.json"
    assert models_file.is_file()
    models_data = json.loads(models_file.read_text(encoding="utf-8"))
    assert "siliconflow" in models_data["providers"]
    prov_models = models_data["providers"]["siliconflow"]["models"]
    m_ids = {m["id"] for m in prov_models}
    assert "Qwen/Qwen2.5-Coder-32B-Instruct" in m_ids

    # Verify applying without pinning thinking level
    spec_applied = MergedProviderSpec(
        name="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-pi-test",
        protocol="openai",
        model="Qwen/Qwen2.5-Coder-32B-Instruct",
    )
    adapter.apply(spec_applied)
    st_data_eff = json.loads(settings_file.read_text(encoding="utf-8"))
    assert "defaultThinkingLevel" not in st_data_eff
    assert "modelThinkingLevels" not in st_data_eff
    status_eff = adapter.get_status()
    assert status_eff.extra_summary == ""

    # Verify refresh_catalog
    assert adapter.refresh_catalog("siliconflow") is True
    assert adapter.refresh_catalog("other") is False

    adapter.clear()
    cleared = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert "model_provider" not in cleared
    if models_file.is_file():
        cleared_models = json.loads(models_file.read_text(encoding="utf-8"))
        assert "siliconflow" not in cleared_models.get("providers", {})
    if settings_file.is_file():
        cleared_st = json.loads(settings_file.read_text(encoding="utf-8"))
        assert "defaultProvider" not in cleared_st
        assert "defaultModel" not in cleared_st
        assert "defaultThinkingLevel" not in cleared_st
    if auth_file.is_file():
        cleared_auth = json.loads(auth_file.read_text(encoding="utf-8"))
        assert "siliconflow" not in cleared_auth


def test_pi_thinking_support_and_anthropic_protocol(tmp_path: Path) -> None:
    from lib.xpx.adapters.pi import _build_pi_model_entry, _resolve_model_effort
    from lib.xpx.store.catalog_store import ModelMetadata

    # Test _resolve_model_effort from catalog and aliases
    assert _resolve_model_effort("deepseek", "deepseek-v4-flash") == "high"
    assert _resolve_model_effort("deepseek", "deepseek-chat") == "high"
    assert _resolve_model_effort("deepseek", "deepseek-reasoner") == "high"
    assert _resolve_model_effort("unknown", "random-text-model") is None

    # Test _build_pi_model_entry with catalog reasoning levels
    meta_reasoning = ModelMetadata(
        id="deepseek-v4-flash",
        display_name="DeepSeek V4 Flash",
        context_window=1000000,
        max_output_tokens=384000,
        supported_reasoning_levels=["none", "low", "high", "max"],
        default_reasoning_level="high",
    )
    entry_reasoning = _build_pi_model_entry(meta_reasoning)
    assert entry_reasoning["reasoning"] is True
    assert "thinkingLevelMap" in entry_reasoning
    t_map = entry_reasoning["thinkingLevelMap"]
    assert "off" not in t_map or t_map["off"] is not None
    assert t_map.get("high") == "high"
    assert t_map.get("low") == "low"

    # Explicit applied effort enables reasoning even on uncataloged models
    meta_custom = ModelMetadata(
        id="custom-uncataloged-model",
        display_name="Custom Uncataloged",
        context_window=128000,
        max_output_tokens=8192,
        supported_reasoning_levels=[],
        default_reasoning_level=None,
    )
    entry_custom_no_eff = _build_pi_model_entry(meta_custom)
    assert entry_custom_no_eff["reasoning"] is False

    entry_custom_eff = _build_pi_model_entry(meta_custom, applied_effort="high")
    assert entry_custom_eff["reasoning"] is True

    # Explicitly disabled model
    meta_disabled = ModelMetadata(
        id="dumb-model",
        display_name="Dumb Model",
        context_window=128000,
        max_output_tokens=8192,
        supported_reasoning_levels=["none"],
        default_reasoning_level=None,
    )
    entry_disabled = _build_pi_model_entry(meta_disabled)
    assert entry_disabled["reasoning"] is False

    # Test PiAdapter with anthropic protocol
    cfg_file = tmp_path / ".pi" / "config.yaml"
    adapter = PiAdapter(config_path=cfg_file)
    assert "anthropic" in adapter.supported_protocols
    assert "openai" in adapter.supported_protocols

    spec_anthropic = MergedProviderSpec(
        name="deepseek",
        base_url="https://api.deepseek.com/anthropic",
        api_key="sk-test-deepseek",
        protocol="anthropic",
        model="deepseek-v4-flash",
    )
    adapter.apply(spec_anthropic)

    models_file = tmp_path / ".pi" / "agent" / "models.json"
    settings_file = tmp_path / ".pi" / "agent" / "settings.json"
    assert models_file.is_file()
    assert settings_file.is_file()

    models_data = json.loads(models_file.read_text(encoding="utf-8"))
    prov = models_data["providers"]["deepseek"]
    assert prov["api"] == "anthropic-messages"
    assert prov["baseUrl"] == "https://api.deepseek.com/anthropic"
    assert prov["apiKey"] == "sk-test-deepseek"

    applied_m = next(m for m in prov["models"] if m["id"] == "deepseek-v4-flash")
    assert applied_m["reasoning"] is True
    m_tmap = applied_m["thinkingLevelMap"]
    assert "off" not in m_tmap or m_tmap["off"] is not None

    st_data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert st_data["defaultProvider"] == "deepseek"
    assert st_data["defaultModel"] == "deepseek-v4-flash"
    assert "defaultThinkingLevel" not in st_data
    # Should not force "off" into modelThinkingLevels
    model_th = st_data.get("modelThinkingLevels", {})
    assert model_th.get("deepseek/deepseek-v4-flash") != "off"


def test_pi_adapter_base_url_normalization(tmp_path: Path) -> None:
    cfg_file = tmp_path / ".pi" / "config.yaml"
    adapter = PiAdapter(config_path=cfg_file)
    models_file = tmp_path / ".pi" / "agent" / "models.json"

    # Anthropic protocol should strip trailing /v1 because Anthropic SDK
    # appends /v1/messages
    spec_anthropic = MergedProviderSpec(
        name="cistern-anthropic",
        base_url="http://127.0.0.1:4000/v1",
        api_key="sk-test",
        protocol="anthropic",
        model="claude-3-7-sonnet",
    )
    adapter.apply(spec_anthropic)

    data = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert data["model_provider"]["api_base"] == "http://127.0.0.1:4000"

    models_data = json.loads(models_file.read_text(encoding="utf-8"))
    prov = models_data["providers"]["cistern-anthropic"]
    assert prov["baseUrl"] == "http://127.0.0.1:4000"
    assert prov["api"] == "anthropic-messages"

    # OpenAI protocol should retain /v1 because OpenAI SDK appends /chat/completions
    spec_openai = MergedProviderSpec(
        name="cistern-openai",
        base_url="http://127.0.0.1:4000/v1",
        api_key="sk-test",
        protocol="openai",
        model="gpt-4o",
    )
    adapter.apply(spec_openai)

    data = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert data["model_provider"]["api_base"] == "http://127.0.0.1:4000/v1"

    models_data = json.loads(models_file.read_text(encoding="utf-8"))
    prov_oa = models_data["providers"]["cistern-openai"]
    assert prov_oa["baseUrl"] == "http://127.0.0.1:4000/v1"
    assert prov_oa["api"] == "openai-completions"


def test_registry() -> None:
    all_adps = get_all_adapters()
    assert set(all_adps.keys()) == {
        "codex",
        "opencode",
        "cursor",
        "claude",
        "agy",
        "pi",
    }
    assert get_adapter("codex").name == "codex"
    assert get_adapter("PI").name == "pi"

    with pytest.raises(SwitchError) as excinfo:
        get_adapter("unknown-client")
    assert "unknown target client: 'unknown-client'" in str(excinfo.value)


def test_adapter_capabilities() -> None:
    codex = get_adapter("codex")
    assert codex.supports_fast is True
    assert codex.supports_web_search is True
    assert codex.supports_wire_api is True

    for name in ["claude", "opencode", "cursor", "agy", "pi"]:
        adp = get_adapter(name)
        assert adp.supports_fast is False
        assert adp.supports_web_search is False
        assert adp.supports_wire_api is False


def test_count_active_cli_instances(monkeypatch: pytest.MonkeyPatch) -> None:
    from lib.xpx.adapters.base import count_active_cli_instances

    class DummyProc:
        def __init__(self, stdout: str):
            self.stdout = stdout

    mock_ps = (
        "  PID ARGS\n"
        " 1001 /usr/bin/codex\n"
        " 1002 /home/user/.nvm/versions/node/v24/bin/codex\n"
        " 1003 /home/user/.codex/bin/codex app-server daemon pid-update-loop\n"
        " 1004 node /path/to/opencode\n"
        " 1005 opencode serve --port 4096\n"
    )
    monkeypatch.setattr("subprocess.run", lambda *a, **k: DummyProc(stdout=mock_ps))

    # Codex should count 1001 and 1002, but exclude 1003 (daemon pattern)
    c_codex = count_active_cli_instances("codex", ["app-server", "pid-update-loop"])
    assert c_codex == 2

    # OpenCode should count 1004, but exclude 1005 (serve pattern)
    c_opencode = count_active_cli_instances("opencode", ["serve", "web"])
    assert c_opencode == 1


def _write_daemon_pid(path: Path, pid: int, started: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(started))
    payload = json.dumps({"pid": pid, "processStartTime": stamp})
    path.write_text(payload, encoding="utf-8")


def test_codex_refresh_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import lib.xpx.adapters.codex as codex_mod

    codex_home = tmp_path / ".codex"
    adapter = CodexAdapter(home=codex_home)
    pid_file = codex_home / "app-server-daemon" / "daemon.pid"

    # 1. Neither socket nor pid file -> nothing to refresh.
    assert adapter.refresh_daemon() == (False, "")

    # 2. Daemon socket without a pid file cannot be addressed: stay visible.
    sock_dir = codex_home / "app-server-control"
    sock_dir.mkdir(parents=True)
    (sock_dir / "app-server-control.sock").touch()
    refreshed, note = adapter.refresh_daemon()
    assert refreshed is False
    assert "pid file is missing" in note

    # 3. Stale pid file from an exited daemon is dropped, not reported.
    _write_daemon_pid(pid_file, 424242, time.time() - 3600)
    monkeypatch.setattr(codex_mod, "_pid_alive", lambda pid: False)
    assert adapter.refresh_daemon() == (False, "")
    assert not pid_file.exists()

    # 4. Daemon newer than auth.json/config.toml -> credentials are current.
    auth_path = codex_home / "auth.json"
    config_path = codex_home / "config.toml"
    auth_path.write_text('{"OPENAI_API_KEY": "sk-new"}\n', encoding="utf-8")
    config_path.write_text('model_provider = "xpx"\n', encoding="utf-8")
    now = time.time()
    for path in (auth_path, config_path):
        os.utime(path, (now - 60, now - 60))
    _write_daemon_pid(pid_file, 4242, now)
    monkeypatch.setattr(codex_mod, "_pid_alive", lambda pid: True)
    assert adapter.refresh_daemon() == (False, "")
    monkeypatch.setattr(codex_mod, "count_active_cli_instances", lambda *a, **k: 2)

    # 5. Credentials written after the daemon started while sessions are open:
    #    refuse, but explain the 401 instead of promising a silent reload.
    os.utime(auth_path, (now + 5, now + 5))
    refreshed, note = adapter.refresh_daemon(force=False)
    assert refreshed is False
    assert "still holds credentials from before this apply" in note
    assert "2 running Codex session(s)" in note
    assert "401" in note
    assert "--restart-daemon" in note

    # 6. force=True stops the daemon and clears its pid file.
    stopped: list[int] = []

    def fake_stop(pid: int) -> tuple[bool, str]:
        stopped.append(pid)
        return True, ""

    monkeypatch.setattr(adapter, "_stop_daemon", fake_stop)
    refreshed, note = adapter.refresh_daemon(force=True)
    assert refreshed is True
    assert stopped == [4242]
    assert "Stopped the stale Codex daemon (pid 4242)" in note
    assert not pid_file.exists()

    # 7. A daemon that refuses to die is reported, never silently swallowed.
    _write_daemon_pid(pid_file, 4243, now)
    monkeypatch.setattr(
        adapter,
        "_stop_daemon",
        lambda pid: (False, "permission denied signalling pid 4243"),
    )
    refreshed, note = adapter.refresh_daemon(force=True)
    assert refreshed is False
    assert "could not stop the Codex daemon (pid 4243)" in note
    assert "permission denied" in note
    assert pid_file.exists()

    # 8. Explicit --restart-daemon restarts even when credentials are current.
    for path in (auth_path, config_path):
        os.utime(path, (now - 60, now - 60))
    stopped.clear()
    monkeypatch.setattr(adapter, "_stop_daemon", fake_stop)
    refreshed, note = adapter.refresh_daemon(force=True)
    assert refreshed is True
    assert stopped == [4243]


def test_codex_stop_daemon_signals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lib.xpx.adapters.codex as codex_mod

    adapter = CodexAdapter(home=tmp_path / ".codex")
    state: dict[str, Any] = {"alive": True, "signals": []}
    clock = SimpleNamespace(now=0.0)

    def monotonic() -> float:
        clock.now += 1.0
        return clock.now

    fake_time = SimpleNamespace(monotonic=monotonic, sleep=lambda s: None)
    monkeypatch.setattr(codex_mod, "time", fake_time)
    monkeypatch.setattr(codex_mod, "_pid_alive", lambda pid: state["alive"])
    monkeypatch.setattr(
        codex_mod, "_proc_cmdline", lambda pid: "codex app-server --managed-daemon"
    )

    def fake_kill(pid: int, sig: int) -> None:
        state["signals"].append(sig)
        state["alive"] = False

    monkeypatch.setattr(codex_mod.os, "kill", fake_kill)
    assert adapter._stop_daemon(9001) == (True, "")
    assert state["signals"] == [signal.SIGTERM]

    # A reused pid that is not the app-server must never be signalled.
    state.update(alive=True, signals=[])
    monkeypatch.setattr(
        codex_mod, "_proc_cmdline", lambda pid: "/usr/bin/node /opt/app.js"
    )
    stopped, reason = adapter._stop_daemon(9001)
    assert stopped is False
    assert "not a Codex app-server" in reason
    assert state["signals"] == []

    # SIGTERM ignored -> escalate to SIGKILL when the platform defines one.
    state.update(alive=True, signals=[])
    monkeypatch.setattr(codex_mod, "_proc_cmdline", lambda pid: "codex app-server")
    sigkill = getattr(signal, "SIGKILL", None)

    def kill_after_sigkill(pid: int, sig: int) -> None:
        state["signals"].append(sig)
        if sigkill is not None and sig == sigkill:
            state["alive"] = False

    monkeypatch.setattr(codex_mod.os, "kill", kill_after_sigkill)
    if sigkill is not None:
        assert adapter._stop_daemon(9001) == (True, "")
        assert state["signals"] == [signal.SIGTERM, sigkill]
    else:
        stopped, reason = adapter._stop_daemon(9001)
        assert stopped is False
        assert "ignored SIGTERM" in reason
        assert state["signals"] == [signal.SIGTERM]

    # Unkillable -> explicit failure instead of a silent no-op.
    state.update(alive=True, signals=[])

    def record_kill(pid: int, sig: int) -> None:
        state["signals"].append(sig)

    monkeypatch.setattr(codex_mod.os, "kill", record_kill)
    stopped, reason = adapter._stop_daemon(9001)
    assert stopped is False
    assert "ignored SIGTERM" in reason


def test_opencode_refresh_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = OpenCodeAdapter()
    monkeypatch.setattr(adapter, "get_binary_path", lambda: "/usr/bin/opencode")
    state_dir = tmp_path / "opencode_state"
    state_dir.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    # 1. No daemon files and no systemd -> no-op
    monkeypatch.setattr("shutil.which", lambda _: None)
    refreshed, note = adapter.refresh_daemon()
    assert refreshed is False
    assert note == ""

    # Create opencode 2.0 service.json
    real_state = tmp_path / ".local" / "state" / "opencode"
    real_state.mkdir(parents=True)
    (real_state / "service.json").write_text("{}", encoding="utf-8")

    # 2. Active instances running -> protected
    monkeypatch.setattr(
        "lib.xpx.adapters.opencode.count_active_cli_instances",
        lambda *a, **k: 2,
    )
    refreshed, note = adapter.refresh_daemon(force=False)
    assert refreshed is False
    assert "Detected 2 active opencode instance(s)" in note

    # 3. Force=True -> restarts opencode 2.0 service daemon
    executed_cmds = []

    class DummyResult:
        returncode = 0

    def mock_run(cmd, *a, **k):
        executed_cmds.append(cmd)
        return DummyResult()

    monkeypatch.setattr("subprocess.run", mock_run)
    refreshed, note = adapter.refresh_daemon(force=True)
    assert refreshed is True
    assert "opencode 2.0 service daemon" in note
    assert ["/usr/bin/opencode", "service", "restart"] in executed_cmds


def test_claude_refresh_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = ClaudeAdapter()
    monkeypatch.setattr(adapter, "get_binary_path", lambda: "/usr/bin/claude")

    # 1. No background agents -> no-op
    class DummyEmptyResult:
        returncode = 0
        stdout = "[]"

    monkeypatch.setattr("subprocess.run", lambda *a, **k: DummyEmptyResult())
    refreshed, note = adapter.refresh_daemon()
    assert refreshed is False
    assert note == ""

    # 2. Active agents running & force=False -> protected
    class DummyActiveResult:
        returncode = 0
        stdout = json.dumps([{"id": "agent-1"}, {"id": "agent-2"}])

    monkeypatch.setattr("subprocess.run", lambda *a, **k: DummyActiveResult())
    refreshed, note = adapter.refresh_daemon(force=False)
    assert refreshed is False
    assert "Detected 2 active claude background session(s)" in note

    # 3. Force=True -> respawn executed
    executed_cmds = []

    def mock_run(cmd, *a, **k):
        executed_cmds.append(cmd)
        if "agents" in cmd:
            return DummyActiveResult()
        res = DummyActiveResult()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", mock_run)
    refreshed, note = adapter.refresh_daemon(force=True)
    assert refreshed is True
    assert "Respawned 2 claude background session(s)" in note


# --- ping probes -------------------------------------------------------------
#
# Each agent CLI has a different non-interactive contract, and getting it wrong
# only shows up at runtime (`pi --prompt` silently meant every probe failed).
# These tests pin the exact argv each adapter emits.

_PING_CASES = [
    # (adapter, expected argv without the prompt, prompt position)
    ("pi", ["pi", "--print", "--no-tools", "--no-session"], "trailing"),
    ("codex", ["codex", "exec", "--ephemeral", "--skip-git-repo-check"], "trailing"),
    ("opencode", ["opencode", "run"], "trailing"),
    ("claude", ["claude", "-p", "--no-session-persistence"], "trailing"),
    ("agy", ["agy", "--print"], "trailing"),
    ("cursor", ["cursor", "--version"], None),
]


def _make_adapter(name: str):
    from lib.xpx.adapters.registry import get_adapter

    return get_adapter(name)


@pytest.mark.parametrize(("name", "prefix", "prompt_pos"), _PING_CASES)
def test_deep_argv_contract(
    name: str,
    prefix: list[str],
    prompt_pos: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin the exact argv each adapter emits for an unscoped probe."""
    import subprocess

    captured: dict[str, Any] = {}

    class FakeProc:
        returncode = 0
        stdout = "hi"
        stderr = ""

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        captured["cmd"] = list(cmd)
        captured["env"] = kwargs.get("env")
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_run)

    ok, out = _make_adapter(name).ping("say hi", timeout=10)

    assert ok is True
    assert out == "hi"
    cmd = captured["cmd"]
    assert cmd[: len(prefix)] == prefix, f"{name}: unexpected argv {cmd}"
    if prompt_pos == "trailing":
        assert cmd[-1] == "say hi", f"{name}: prompt must be positional"
    else:
        assert cmd == prefix, f"{name}: must not pass a prompt"


def test_no_adapter_uses_unknown_prompt_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--prompt` is not a flag on every CLI; guard the regression directly."""
    import subprocess

    seen: list[list[str]] = []

    class FakeProc:
        returncode = 0
        stdout = "hi"
        stderr = ""

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        seen.append(list(cmd))
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_run)

    for name, _prefix, _pos in _PING_CASES:
        _make_adapter(name).ping("say hi", timeout=10)

    offenders = [cmd for cmd in seen if "--prompt" in cmd]
    assert offenders == [], f"unexpected --prompt usage: {offenders}"


def test_opencode_deep_isolates_session_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe must not append to the user's real opencode session history.

    `opencode run` always persists a session and has no opt-out flag, so the
    adapter redirects its database to a temp file.
    """
    import subprocess

    captured: dict[str, Any] = {}

    class FakeProc:
        returncode = 0
        stdout = "hi"
        stderr = ""

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        captured["env"] = dict(kwargs.get("env") or {})
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_run)

    ok, _ = _make_adapter("opencode").ping("say hi", timeout=10)
    assert ok is True
    env = captured["env"]
    assert "OPENCODE_DB" in env, "probe must redirect the opencode database"
    assert "xpx-ping-" in env["OPENCODE_DB"]


def test_deep_failure_and_timeout_are_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    class FailProc:
        returncode = 2
        stdout = ""
        stderr = "Unknown option: --prompt"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: FailProc())
    ok, out = _make_adapter("pi").ping("say hi", timeout=10)
    assert ok is False
    assert "Unknown option" in out

    def raise_timeout(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(cmd="pi", timeout=5)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    ok, out = _make_adapter("pi").ping("say hi", timeout=5)
    assert ok is False
    assert "timed out after 5s" in out


def test_deep_missing_binary_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def raise_missing(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise FileNotFoundError("pi")

    monkeypatch.setattr(subprocess, "run", raise_missing)
    ok, out = _make_adapter("pi").ping("say hi", timeout=5)
    assert ok is False
    assert "not found on PATH" in out


def test_stderr_noise_does_not_shadow_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Startup warnings land on stderr; they must not be reported as the answer."""
    import subprocess

    class NoisyProc:
        returncode = 0
        stdout = "the real answer"
        stderr = "Warning: extension noise\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: NoisyProc())
    ok, out = _make_adapter("pi").ping("say hi", timeout=10)
    assert ok is True
    assert out == "the real answer"


# --- provider-scoped ping ----------------------------------------------------
#
# `xpx test <provider> --deep` used to accept any string and silently probe
# whatever the client had configured, producing a green result for a provider
# that was never contacted. A scoped probe must either target that provider or
# fail loudly.


def _spec(name: str = "workbuddy2api", model: str = "cn:auto"):
    from lib.xpx.adapters.base import MergedProviderSpec

    return MergedProviderSpec(
        name=name,
        base_url="https://example.test/v1",
        api_key="sk-test",
        protocol="openai",
        model=model,
    )


def test_pi_scoped_deep_targets_named_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    captured: dict[str, Any] = {}

    class FakeProc:
        returncode = 0
        stdout = "hi"
        stderr = ""

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        captured["cmd"] = list(cmd)
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_run)

    ok, _ = _make_adapter("pi").ping("say hi", 10, _spec())
    assert ok is True
    cmd = captured["cmd"]
    assert "--model" in cmd
    assert cmd[cmd.index("--model") + 1] == "workbuddy2api/cn:auto"
    assert "--api-key" in cmd, "scoped probe must supply the provider credential"
    assert cmd[-1] == "say hi"


def test_opencode_scoped_deep_passes_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    captured: dict[str, Any] = {}

    class FakeProc:
        returncode = 0
        stdout = "hi"
        stderr = ""

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        captured["cmd"] = list(cmd)
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_run)

    ok, _ = _make_adapter("opencode").ping("say hi", 10, _spec())
    assert ok is True
    cmd = captured["cmd"]
    assert "-m" in cmd
    assert cmd[cmd.index("-m") + 1] == "workbuddy2api/cn:auto"


def test_scoped_deep_without_model_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider with no model selected must not silently probe a default."""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    spec = _spec(model="")
    for name in ("pi", "opencode"):
        ok, out = _make_adapter(name).ping("say hi", 10, spec)
        assert ok is False, name
        assert "no model selected" in out, name


@pytest.mark.parametrize("name", ["codex", "claude", "agy", "cursor"])
def test_unsupported_scoped_deep_fails_loudly(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adapters that cannot redirect a single run must refuse, not fake success."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(list(cmd))
        raise AssertionError("must not spawn the CLI for an unsupported probe")

    import subprocess

    monkeypatch.setattr(subprocess, "run", fake_run)

    ok, out = _make_adapter(name).ping("say hi", 10, _spec())
    assert ok is False, f"{name} must not report success for a scoped probe"
    assert "not supported" in out
    assert calls == []


def test_deep_unknown_provider_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A typo in the provider name must fail before any CLI runs."""
    from lib.common.errors import SwitchError
    from lib.xpx.commands.cmd_test_ping import run_test

    monkeypatch.setenv("XPX_HOME", str(tmp_path / ".xpx"))

    args = type(
        "Args",
        (),
        {
            "provider": "definitely-not-a-provider",
            "target": "pi",
            "deep": True,
            "all": False,
            "prompt": "hi",
            "timeout": 5,
            "model": None,
        },
    )()

    with pytest.raises(SwitchError, match="unknown provider"):
        run_test(args)


def test_deep_all_keeps_explicit_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--all` plus an explicit list must combine, not silently drop the list.

    Detection is stubbed: a CI runner has no agent CLIs installed, so asserting
    against the real detection result made this pass locally and fail there.
    """
    from lib.xpx.commands import cmd_test_ping

    monkeypatch.setattr(
        cmd_test_ping,
        "detect_installed_adapters",
        lambda: {"codex": object(), "claude": object()},
    )

    targets = cmd_test_ping._resolve_deep_targets("pi", deep_all=True)
    assert targets == ["claude", "codex", "pi"], targets


def test_deep_all_uses_detected_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no explicit target, `--all` expands to whatever is installed."""
    from lib.xpx.commands import cmd_test_ping

    monkeypatch.setattr(
        cmd_test_ping,
        "detect_installed_adapters",
        lambda: {"codex": object(), "pi": object()},
    )
    assert cmd_test_ping._resolve_deep_targets(None, deep_all=True) == [
        "codex",
        "pi",
    ]


def test_deep_all_without_any_installed_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--all` on a machine with no agent CLIs must fail clearly."""
    from lib.common.errors import SwitchError
    from lib.xpx.commands import cmd_test_ping

    monkeypatch.setattr(cmd_test_ping, "detect_installed_adapters", dict)

    with pytest.raises(SwitchError, match="no supported target clients detected"):
        cmd_test_ping._resolve_deep_targets(None, deep_all=True)


def test_deep_requires_target() -> None:
    from lib.common.errors import SwitchError
    from lib.xpx.commands.cmd_test_ping import _resolve_deep_targets

    with pytest.raises(SwitchError, match="target client required"):
        _resolve_deep_targets(None, deep_all=False)


def test_noise_lines_are_stripped_from_probe_output() -> None:
    """Startup extension warnings must never be shown as the probe result."""
    from lib.xpx.adapters.base import _strip_noise

    stderr = (
        'Warning: Extension package "builtin:mcp": registers command `/mcp`, so\n'
        'Warning: Extension package "pi-subagents": peerDependencies\n'
        "Note: something informational\n"
        '401: {"code":"invalid_api_key"}\n'
    )
    assert _strip_noise(stderr) == '401: {"code":"invalid_api_key"}'


# --- xpx test --deep routing ------------------------------------------------
#
# `ping` was folded into `test --deep`. These tests pin that the default stays
# shallow (fast, HTTP only) and that --deep is the only path that spawns CLIs.


def test_test_shallow_does_not_spawn_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Default `xpx test` must stay a cheap HTTP probe."""
    import subprocess

    from lib.xpx.commands.cmd_test_ping import run_test

    # Empty XPX_HOME so no real provider is contacted.
    monkeypatch.setenv("XPX_HOME", str(tmp_path / ".xpx"))

    def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise AssertionError("shallow test must not spawn any agent CLI")

    monkeypatch.setattr(subprocess, "run", boom)

    no_providers = type("Args", (), {"provider": None, "deep": False, "all": True})()
    assert run_test(no_providers) == 0
    assert "No providers configured." in capsys.readouterr().out


def test_test_deep_dispatches_to_clients(monkeypatch) -> None:
    """`--deep` must reach the adapter layer."""
    from lib.xpx.commands import cmd_test_ping

    called: dict[str, object] = {}

    def fake_deep(args):  # type: ignore[no-untyped-def]
        called["deep"] = True
        return 0

    def fake_shallow(args):  # type: ignore[no-untyped-def]
        called["deep"] = False
        return 0

    monkeypatch.setattr(cmd_test_ping, "_run_deep_test", fake_deep)
    monkeypatch.setattr(cmd_test_ping, "_run_shallow_test", fake_shallow)

    cmd_test_ping.run_test(type("Args", (), {"deep": True})())
    assert called["deep"] is True

    cmd_test_ping.run_test(type("Args", (), {"deep": False})())
    assert called["deep"] is False


def test_pi_model_input_modalities_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.xpx.adapters.pi import _build_pi_model_entry
    from lib.xpx.models.catalog import add_model_to_catalog
    from lib.xpx.store.catalog_store import ModelMetadata
    from lib.xpx.store.provider_store import ProviderSpec, ProviderStore

    # 1. Direct entry building: vision, text-only, and filtering unsupported modalities
    vision_meta = ModelMetadata(
        id="deepseek-v4.1-flash",
        display_name="DeepSeek V4.1 Flash",
        input_modalities=["text", "image"],
    )
    assert _build_pi_model_entry(vision_meta)["input"] == ["text", "image"]

    text_meta = ModelMetadata(
        id="deepseek-v4-flash",
        display_name="DeepSeek V4 Flash",
        input_modalities=["text"],
    )
    assert _build_pi_model_entry(text_meta)["input"] == ["text"]

    multimodal_meta = ModelMetadata(
        id="gemini-4-argon",
        display_name="Gemini 4 Argon",
        input_modalities=["audio", "image", "text", "video"],
    )
    assert _build_pi_model_entry(multimodal_meta)["input"] == ["text", "image"]

    # 2. End-to-end: catalog + custom --modalities -> PiAdapter.apply -> models.json
    xpx_home = tmp_path / ".xpx"
    pi_home = tmp_path / "pi-home"
    monkeypatch.setenv("XPX_HOME", str(xpx_home))
    monkeypatch.setenv("PI_HOME", str(pi_home))

    ProviderStore().save(
        ProviderSpec(
            name="workbuddy",
            base_url="https://api.example.com/v1",
            api_key="sk-test",
            default_model="deepseek-v4.1-flash",
        )
    )
    add_model_to_catalog(
        "workbuddy",
        "custom-vision-sg",
        modalities=["text", "image"],
    )

    adapter = PiAdapter()
    adapter.apply(
        MergedProviderSpec(
            name="workbuddy",
            base_url="https://api.example.com/v1",
            api_key="sk-test",
            protocol="openai",
            model="deepseek-v4.1-flash",
        )
    )

    models_data = json.loads(adapter.models_path.read_text(encoding="utf-8"))
    by_id = {m["id"]: m for m in models_data["providers"]["workbuddy"]["models"]}
    assert by_id["deepseek-v4.1-flash"]["input"] == ["text", "image"]
    assert by_id["custom-vision-sg"]["input"] == ["text", "image"]

    # refresh_catalog preserves vision modalities as well
    assert adapter.refresh_catalog("workbuddy") is True
    refreshed = json.loads(adapter.models_path.read_text(encoding="utf-8"))
    ref_by_id = {m["id"]: m for m in refreshed["providers"]["workbuddy"]["models"]}
    assert ref_by_id["deepseek-v4.1-flash"]["input"] == ["text", "image"]
    assert ref_by_id["custom-vision-sg"]["input"] == ["text", "image"]


def test_opencode_model_modalities_and_attachment(tmp_path: Path) -> None:
    from lib.xpx.adapters.opencode import _build_opencode_model_entry
    from lib.xpx.store.catalog_store import ModelMetadata

    vision_entry = _build_opencode_model_entry(
        ModelMetadata(
            id="deepseek-v4.1-flash",
            display_name="DeepSeek V4.1 Flash",
            input_modalities=["text", "image"],
        )
    )
    assert vision_entry["modalities"] == {
        "input": ["text", "image"],
        "output": ["text"],
    }
    assert vision_entry["attachment"] is True

    text_entry = _build_opencode_model_entry(
        ModelMetadata(
            id="deepseek-v4-flash",
            display_name="DeepSeek V4 Flash",
            input_modalities=["text"],
        )
    )
    assert text_entry["modalities"] == {"input": ["text"], "output": ["text"]}
    assert text_entry["attachment"] is False

    multimodal_entry = _build_opencode_model_entry(
        ModelMetadata(
            id="gemini-4-argon",
            display_name="Gemini 4 Argon",
            input_modalities=["audio", "image", "text", "video", "unknown"],
        )
    )
    assert multimodal_entry["modalities"] == {
        "input": ["text", "audio", "image", "video"],
        "output": ["text"],
    }
    assert multimodal_entry["attachment"] is True

    cfg_dir = tmp_path / "config" / "opencode"
    data_dir = tmp_path / "data" / "opencode"
    adapter = OpenCodeAdapter(config_dir=cfg_dir, data_dir=data_dir)
    adapter.apply(
        MergedProviderSpec(
            name="cistern",
            base_url="https://api.example.com/v1",
            api_key="sk-test",
            protocol="openai",
            model="deepseek-v4.1-flash",
        )
    )

    cfg_data = json.loads((cfg_dir / "opencode.json").read_text(encoding="utf-8"))
    model_cfg = cfg_data["provider"]["cistern"]["models"]["deepseek-v4.1-flash"]
    assert model_cfg["modalities"] == {
        "input": ["text", "image"],
        "output": ["text"],
    }
    assert model_cfg["attachment"] is True

    models_json = json.loads((cfg_dir / "models.json").read_text(encoding="utf-8"))
    by_id = {m["id"]: m for m in models_json["models"]}
    assert by_id["deepseek-v4.1-flash"]["modalities"] == {
        "input": ["text", "image"],
        "output": ["text"],
    }
    assert by_id["deepseek-v4.1-flash"]["attachment"] is True

    assert adapter.refresh_catalog("cistern") is True
    refreshed_models = json.loads((cfg_dir / "models.json").read_text(encoding="utf-8"))
    ref_by_id = {m["id"]: m for m in refreshed_models["models"]}
    assert ref_by_id["deepseek-v4.1-flash"]["attachment"] is True
