from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from cli.xpx import main as xpx_main
from lib.xpx.parsers.run import split_run_argv
from lib.xpx.store.account_store import AccountSpec, AccountStore
from lib.xpx.store.provider_store import ProviderSpec, ProviderStore


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    xpx_home = home / ".xpx"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("XPX_HOME", str(xpx_home))
    monkeypatch.delenv("AGY_CLI_DIR", raising=False)
    monkeypatch.delenv("AGY_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("PI_HOME", raising=False)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv("PI_CONFIG_PATH", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_DATA_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_SETTINGS_PATH", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return home


def _seed_providers_and_accounts(home: Path) -> None:
    pv_store = ProviderStore()
    pv_store.save(
        ProviderSpec(
            name="providerA",
            base_url="https://api.a.example/v1",
            api_key="sk-provider-a-secret",
            protocol="openai",
            default_model="gpt-5.4",
        )
    )
    pv_store.save(
        ProviderSpec(
            name="providerB",
            base_url="https://api.b.example/v1",
            api_key="sk-provider-b-secret-1234",
            protocol="openai",
            default_model="deepseek-v4.1-flash",
        )
    )
    pv_store.save(
        ProviderSpec(
            name="claudeB",
            base_url="https://api.claude-b.example/v1",
            api_key="sk-claude-b-secret-9999",
            protocol="anthropic",
            default_model="claude-sonnet-5",
        )
    )

    acc_store = AccountStore()
    acc_store.save(
        AccountSpec(
            target="agy",
            name="accountA",
            account_type="google-oauth",
            token_data={"access_token": "tok-a", "email": "a@example.com"},
        )
    )
    acc_store.save(
        AccountSpec(
            target="agy",
            name="accountB",
            account_type="google-oauth",
            token_data={"access_token": "tok-b", "email": "b@example.com"},
        )
    )


def test_split_run_argv_positional_boundary() -> None:
    xpx_args, agent_args = split_run_argv(
        ["run", "agy", "accountB", "--effort", "high", "--dangerously-skip-permissions"]
    )
    assert xpx_args == ["run", "agy", "accountB"]
    assert agent_args == ["--effort", "high", "--dangerously-skip-permissions"]

    xpx_args, agent_args = split_run_argv(
        ["run", "agy", "--account", "accountB", "--mode", "plan"]
    )
    assert xpx_args == ["run", "agy", "--account", "accountB"]
    assert agent_args == ["--mode", "plan"]

    xpx_args, agent_args = split_run_argv(
        ["run", "--account=accountB", "agy", "--effort", "high"]
    )
    assert xpx_args == ["run", "--account=accountB", "agy"]
    assert agent_args == ["--effort", "high"]

    xpx_args, agent_args = split_run_argv(["run", "agy", "accountB", "--help"])
    assert xpx_args == ["run", "agy", "accountB"]
    assert agent_args == ["--help"]

    xpx_args, agent_args = split_run_argv(["run", "--help"])
    assert xpx_args == ["run", "--help"]
    assert agent_args == []

    xpx_args, agent_args = split_run_argv(
        [
            "run",
            "--share-session",
            "--dry-run",
            "--wire-api",
            "chat",
            "codex",
            "providerB",
            "--model",
            "o3",
        ]
    )
    assert xpx_args == [
        "run",
        "--share-session",
        "--dry-run",
        "--wire-api",
        "chat",
        "codex",
        "providerB",
    ]
    assert agent_args == ["--model", "o3"]

    xpx_args, agent_args = split_run_argv(
        ["run", "agy", "accountB", "--", "--model", "foo"]
    )
    assert xpx_args == ["run", "agy", "accountB"]
    assert agent_args == ["--model", "foo"]


def test_run_agy_ephemeral_and_share_session(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_providers_and_accounts(isolated_env)
    (isolated_env / ".gitconfig").write_text("[user]\nname=Tester\n", encoding="utf-8")

    real_cli = isolated_env / ".gemini" / "antigravity-cli"
    (real_cli / "conversations").mkdir(parents=True)
    (real_cli / "conversations" / "conv1.json").write_text("{}", encoding="utf-8")
    (real_cli / "mcp.json").write_text('{"servers": {}}', encoding="utf-8")
    (real_cli / "antigravity-oauth-token").write_text(
        json.dumps({"access_token": "tok-a"}), encoding="utf-8"
    )
    (real_cli / "antigravity-oauth-token-unified").write_text(
        json.dumps({"token": {"access_token": "stale-unified"}}), encoding="utf-8"
    )

    captured: dict[str, Any] = {}

    def fake_which(name: str, path: str | None = None) -> str | None:
        return f"/usr/bin/{name}"

    def fake_run(
        cmd: list[str], env: dict[str, str] | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        assert env is not None
        tmp_home = Path(env["HOME"])
        captured["cmd"] = list(cmd)
        captured["tmp_home"] = tmp_home
        captured["env"] = dict(env)
        captured["force_file_env"] = env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")
        cli_dir = tmp_home / ".gemini/antigravity-cli"
        captured["token"] = json.loads(
            (cli_dir / "antigravity-oauth-token").read_text(encoding="utf-8")
        )
        captured["token_files"] = {
            p.name: json.loads(p.read_text(encoding="utf-8"))
            for p in cli_dir.glob("*oauth-token*")
            if p.is_file()
        }
        captured["gitconfig_exists"] = (tmp_home / ".gitconfig").is_file()
        captured["mcp_exists"] = (
            tmp_home / ".gemini/antigravity-cli/mcp.json"
        ).is_file()
        captured["conv_exists"] = (
            tmp_home / ".gemini/antigravity-cli/conversations"
        ).exists()
        captured["conv_is_symlink"] = (
            tmp_home / ".gemini/antigravity-cli/conversations"
        ).is_symlink()
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)

    rc = xpx_main(
        ["run", "agy", "accountB", "--effort", "high", "--dangerously-skip-permissions"]
    )
    assert rc == 0
    assert captured["cmd"] == [
        "agy",
        "--effort",
        "high",
        "--dangerously-skip-permissions",
    ]
    assert captured["token"]["token"]["access_token"] == "tok-b"
    assert captured["token"]["auth_method"] == "consumer"
    assert captured["force_file_env"] == "1"
    assert len(captured["token_files"]) == 4
    for name, data in captured["token_files"].items():
        assert data["token"]["access_token"] == "tok-b", name
    assert captured["gitconfig_exists"] is True
    assert captured["mcp_exists"] is True
    assert captured["conv_exists"] is False
    # Temp directory cleaned up, real files untouched
    assert not captured["tmp_home"].exists()
    assert json.loads(
        (real_cli / "antigravity-oauth-token").read_text(encoding="utf-8")
    ) == {"access_token": "tok-a"}
    assert (isolated_env / ".gitconfig").is_file()

    # Now with --share-session
    rc_shared = xpx_main(["run", "--share-session", "agy", "--account", "accountB"])
    assert rc_shared == 0
    assert captured["conv_exists"] is True
    if sys.platform == "win32":
        assert captured["env"].get("USERPROFILE") == str(captured["tmp_home"])
    if os.name != "nt":
        assert captured["conv_is_symlink"] is True
    assert (isolated_env / ".gitconfig").is_file()


def test_run_codex_pi_opencode_claude(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_providers_and_accounts(isolated_env)

    # Seed existing real configs for codex, pi, opencode, claude
    codex_dir = isolated_env / ".codex"
    (codex_dir / "rules").mkdir(parents=True)
    (codex_dir / "sessions").mkdir(parents=True)
    (codex_dir / "auth.json").write_text(
        json.dumps({"OPENAI_API_KEY": "sk-real-codex"}), encoding="utf-8"
    )
    (codex_dir / "config.toml").write_text('model = "gpt-5.4"\n', encoding="utf-8")

    pi_dir = isolated_env / ".pi" / "agent"
    (pi_dir / "extensions").mkdir(parents=True)
    (pi_dir / "sessions").mkdir(parents=True)
    (pi_dir / "auth.json").write_text(
        json.dumps({"providerA": {"type": "api_key", "key": "sk-real-pi"}}),
        encoding="utf-8",
    )

    oc_cfg_dir = isolated_env / ".config" / "opencode"
    oc_data_dir = isolated_env / ".local" / "share" / "opencode"
    oc_cfg_dir.mkdir(parents=True)
    oc_data_dir.mkdir(parents=True)
    (oc_cfg_dir / "opencode.json").write_text(
        json.dumps({"theme": "dark", "model": "providerA/gpt-5.4"}), encoding="utf-8"
    )

    claude_dir = isolated_env / ".claude"
    (claude_dir / "skills").mkdir(parents=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-real-claude"}}), encoding="utf-8"
    )

    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")

    seen: dict[str, Any] = {}

    def fake_run(
        cmd: list[str], env: dict[str, str] | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        assert env is not None
        seen["cmd"] = list(cmd)
        seen["env"] = dict(env)
        binary = cmd[0]
        if binary == "codex":
            ch = Path(env["CODEX_HOME"])
            seen["codex_auth"] = json.loads((ch / "auth.json").read_text("utf-8"))
            seen["codex_rules_exists"] = (ch / "rules").exists()
            seen["codex_rules_link"] = (ch / "rules").is_symlink()
            seen["codex_sessions_exists"] = (ch / "sessions").exists()
            seen["codex_sessions_link"] = (ch / "sessions").is_symlink()
        elif binary == "pi":
            pa = Path(env["PI_CODING_AGENT_DIR"])
            seen["pi_auth"] = json.loads((pa / "auth.json").read_text("utf-8"))
            seen["pi_models"] = json.loads((pa / "models.json").read_text("utf-8"))
            seen["pi_ext_exists"] = (pa / "extensions").exists()
            seen["pi_ext_link"] = (pa / "extensions").is_symlink()
            seen["pi_sessions_exists"] = (pa / "sessions").exists()
            seen["pi_sessions_link"] = (pa / "sessions").is_symlink()
        elif binary == "opencode":
            oc = Path(env["OPENCODE_CONFIG_DIR"])
            cfg = json.loads((oc / "opencode.json").read_text("utf-8"))
            seen["oc_cfg"] = cfg
            seen["oc_db"] = env["OPENCODE_DB"]
        elif binary == "claude":
            seen["claude_cfg_dir"] = env.get("CLAUDE_CONFIG_DIR")
            seen["claude_base_url"] = env.get("ANTHROPIC_BASE_URL")
            seen["claude_api_key"] = env.get("ANTHROPIC_API_KEY")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    # 1. Codex (isolated + shared session)
    assert xpx_main(["run", "--wire-api", "chat", "codex", "providerB", "exec"]) == 0
    assert seen["cmd"] == ["codex", "exec"]
    assert seen["codex_auth"]["OPENAI_API_KEY"] == "sk-provider-b-secret-1234"
    assert seen["codex_rules_exists"] is True
    assert seen["codex_sessions_exists"] is False
    if os.name != "nt":
        assert seen["codex_rules_link"] is True
    assert (
        json.loads((codex_dir / "auth.json").read_text("utf-8"))["OPENAI_API_KEY"]
        == "sk-real-codex"
    )
    assert xpx_main(["run", "--share-session", "codex", "providerB"]) == 0
    assert seen["codex_sessions_exists"] is True
    if os.name != "nt":
        assert seen["codex_sessions_link"] is True

    # 2. Pi (vision capabilities preserved, isolated vs shared session)
    assert (
        xpx_main(["run", "pi", "providerB/deepseek-v4.1-flash", "--thinking", "high"])
        == 0
    )
    assert seen["cmd"] == ["pi", "--thinking", "high"]
    assert seen["pi_auth"]["providerB"]["key"] == "sk-provider-b-secret-1234"
    pi_models = {
        m["id"]: m for m in seen["pi_models"]["providers"]["providerB"]["models"]
    }
    assert pi_models["deepseek-v4.1-flash"]["input"] == ["text", "image"]
    assert seen["pi_ext_exists"] is True
    assert seen["pi_sessions_exists"] is False
    if os.name != "nt":
        assert seen["pi_ext_link"] is True
    assert xpx_main(["run", "--share-session", "pi", "providerB"]) == 0
    assert seen["pi_sessions_exists"] is True
    if os.name != "nt":
        assert seen["pi_sessions_link"] is True

    # 3. OpenCode (theme preserved, isolated vs shared DB)
    assert xpx_main(["run", "opencode", "providerB", "run", "hi"]) == 0
    assert seen["cmd"] == ["opencode", "run", "hi"]
    assert seen["oc_cfg"]["theme"] == "dark"
    assert seen["oc_cfg"]["model"] == "providerB/deepseek-v4.1-flash"
    assert seen["oc_db"] != str(oc_data_dir / "opencode.db")
    assert xpx_main(["run", "--share-session", "opencode", "providerB"]) == 0
    assert seen["oc_db"] == str(oc_data_dir / "opencode.db")
    assert (
        json.loads((oc_cfg_dir / "opencode.json").read_text("utf-8"))["model"]
        == "providerA/gpt-5.4"
    )

    # 4. Claude (isolated vs shared session via --settings)
    assert xpx_main(["run", "claude", "claudeB", "--dangerously-skip-permissions"]) == 0
    assert seen["cmd"] == ["claude", "--dangerously-skip-permissions"]
    assert seen["claude_cfg_dir"] is not None
    assert seen["claude_base_url"] == "https://api.claude-b.example"
    assert seen["claude_api_key"] == "sk-claude-b-secret-9999"

    assert xpx_main(["run", "--share-session", "claude", "claudeB", "-p", "hi"]) == 0
    assert seen["cmd"][:2] == ["claude", "--settings"]
    assert seen["cmd"][3:] == ["-p", "hi"]
    assert seen["claude_cfg_dir"] is None
    assert (
        json.loads((claude_dir / "settings.json").read_text("utf-8"))["env"][
            "ANTHROPIC_API_KEY"
        ]
        == "sk-real-claude"
    )


def test_run_dry_run_keep_tmp_env_errors_and_exit_code(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_providers_and_accounts(isolated_env)

    # 1. --dry-run must not invoke subprocess and must mask secrets
    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("dry-run must not spawn subprocess")

    monkeypatch.setattr(subprocess, "run", boom)
    rc = xpx_main(
        [
            "run",
            "--dry-run",
            "--env",
            "HTTP_PROXY=http://127.0.0.1:7890",
            "--env",
            "MY_SECRET_TOKEN=super-secret-value-9999",
            "claude",
            "claudeB",
            "--dangerously-skip-permissions",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Dry run for 'claude'" in out
    assert "sk-claude-b-secret-9999" not in out
    assert "super-secret-value-9999" not in out
    assert "HTTP_PROXY=http://127.0.0.1:7890" in out
    assert "--dangerously-skip-permissions" in out

    # 2. --keep-tmp keeps temp dir and propagates exit code
    kept_dirs: list[Path] = []

    def fake_run(
        cmd: list[str], env: dict[str, str] | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        assert env is not None
        kept_dirs.append(Path(env["PI_CODING_AGENT_DIR"]).parent)
        return subprocess.CompletedProcess(cmd, 42)

    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)

    rc_code = xpx_main(["run", "--keep-tmp", "pi", "providerB"])
    assert rc_code == 42
    assert len(kept_dirs) == 1
    assert kept_dirs[0].is_dir()
    shutil.rmtree(kept_dirs[0], ignore_errors=True)

    # 3. Unsupported target (cursor) and invalid --env
    assert xpx_main(["run", "cursor", "providerB"]) == 1
    assert "does not support ephemeral" in capsys.readouterr().err

    assert xpx_main(["run", "--env", "INVALID_NO_EQUALS", "pi", "providerB"]) == 1
    assert "KEY=VALUE" in capsys.readouterr().err


def test_sanitize_subprocess_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from lib.common.common_store import sanitize_subprocess_env

    # 1. Non-frozen environment keeps LD_LIBRARY_PATH intact
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    non_frozen = sanitize_subprocess_env({"LD_LIBRARY_PATH": "/custom/lib"})
    assert non_frozen["LD_LIBRARY_PATH"] == "/custom/lib"

    # 2. Frozen + empty LD_LIBRARY_PATH_ORIG drops both variables
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/_MEIHw732n", raising=False)
    cleaned_empty = sanitize_subprocess_env(
        {
            "LD_LIBRARY_PATH": "/tmp/_MEIHw732n",
            "LD_LIBRARY_PATH_ORIG": "",
            "PATH": "/usr/bin",
        }
    )
    assert "LD_LIBRARY_PATH" not in cleaned_empty
    assert "LD_LIBRARY_PATH_ORIG" not in cleaned_empty
    assert cleaned_empty["PATH"] == "/usr/bin"

    # 3. Frozen + non-empty LD_LIBRARY_PATH_ORIG restores original value
    cleaned_orig = sanitize_subprocess_env(
        {
            "LD_LIBRARY_PATH": f"/tmp/_MEIHw732n{os.pathsep}/opt/user/lib",
            "LD_LIBRARY_PATH_ORIG": "/opt/user/lib",
        }
    )
    assert cleaned_orig["LD_LIBRARY_PATH"] == "/opt/user/lib"
    assert "LD_LIBRARY_PATH_ORIG" not in cleaned_orig

    # 4. Frozen without *_ORIG strips only _MEIPASS entries and keeps user paths
    cleaned_stripped = sanitize_subprocess_env(
        {
            "LD_LIBRARY_PATH": f"/tmp/_MEIHw732n{os.pathsep}/opt/custom/lib",
            "DYLD_LIBRARY_PATH": "/tmp/_MEIHw732n",
        }
    )
    assert cleaned_stripped["LD_LIBRARY_PATH"] == "/opt/custom/lib"
    assert "DYLD_LIBRARY_PATH" not in cleaned_stripped

    # 5. Frozen strips SSL_CERT_FILE pointing into _MEIPASS, keeps external certs
    cleaned_meipass_cert = sanitize_subprocess_env(
        {"SSL_CERT_FILE": "/tmp/_MEIHw732n/certifi/cacert.pem"}
    )
    assert "SSL_CERT_FILE" not in cleaned_meipass_cert

    cleaned_user_cert = sanitize_subprocess_env(
        {"SSL_CERT_FILE": "/etc/ssl/custom-ca.pem"}
    )
    assert cleaned_user_cert["SSL_CERT_FILE"] == "/etc/ssl/custom-ca.pem"


def test_ensure_ssl_cert_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ssl
    import sys
    from types import SimpleNamespace

    from lib.common import network

    monkeypatch.setattr(sys, "platform", "darwin")

    # 1. Existing SSL_CERT_FILE / SSL_CERT_DIR is preserved untouched
    monkeypatch.setenv("SSL_CERT_FILE", "/custom/ca.pem")
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    assert network.ensure_ssl_cert_file() == "/custom/ca.pem"

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", "/custom/certs")
    assert network.ensure_ssl_cert_file() is None
    assert "SSL_CERT_FILE" not in os.environ
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    # 2. When default OpenSSL paths are missing, uses certifi.where()
    fake_ca = tmp_path / "cacert.pem"
    fake_ca.write_text("CA", encoding="utf-8")
    monkeypatch.setattr(
        ssl,
        "get_default_verify_paths",
        lambda: SimpleNamespace(cafile=None, capath=None),
    )
    monkeypatch.setitem(
        sys.modules,
        "certifi",
        SimpleNamespace(where=lambda: str(fake_ca)),
    )
    assert network.ensure_ssl_cert_file() == str(fake_ca)
    assert os.environ["SSL_CERT_FILE"] == str(fake_ca)

    # 3. Without certifi, falls back to existing system CA bundle
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setitem(sys.modules, "certifi", None)
    sys_ca = tmp_path / "system-cert.pem"
    sys_ca.write_text("SYS", encoding="utf-8")
    monkeypatch.setattr(network, "_SYSTEM_CA_BUNDLES", (str(sys_ca),))
    assert network.ensure_ssl_cert_file() == str(sys_ca)
    assert os.environ["SSL_CERT_FILE"] == str(sys_ca)


def test_run_agy_strips_pyinstaller_ld_library_path(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    _seed_providers_and_accounts(isolated_env)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/_MEIHw732n", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIHw732n")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "")

    captured_env: dict[str, str] = {}

    def fake_run(
        cmd: list[str], env: dict[str, str] | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        assert env is not None
        captured_env.update(env)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)

    rc = xpx_main(["run", "agy", "accountB", "--print", "hi"])
    assert rc == 0
    assert "LD_LIBRARY_PATH" not in captured_env
    assert "LD_LIBRARY_PATH_ORIG" not in captured_env
