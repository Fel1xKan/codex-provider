from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from lib.common.common_store import (
    atomic_write_bytes,
    ensure_private_dir,
    sanitize_subprocess_env,
)
from lib.common.errors import SwitchError
from lib.xpx.adapters.base import (
    EphemeralLaunchSpec,
    MergedProviderSpec,
    TargetAdapter,
    TargetStatus,
    cleanup_ephemeral_dir,
    make_ephemeral_dir,
    run_probe_command,
    symlink_dir_entries,
)


def get_claude_settings_path() -> Path:
    override = os.environ.get("CLAUDE_SETTINGS_PATH")
    if override:
        return Path(override)
    override_home = os.environ.get("CLAUDE_HOME")
    if override_home:
        return Path(override_home) / "settings.json"
    return Path.home() / ".claude" / "settings.json"


class ClaudeAdapter(TargetAdapter):
    name = "claude"
    display_name = "Claude Code"
    supported_protocols = ["anthropic", "openai"]

    binary_name = "claude"
    package_name = "@anthropic-ai/claude-code"
    supports_ephemeral_run = True

    def __init__(self, settings_path: Path | None = None) -> None:
        self._settings_path = settings_path

    @property
    def path(self) -> Path:
        return self._settings_path or get_claude_settings_path()

    def detect(self) -> bool:
        return self.path.parent.is_dir() or shutil.which("claude") is not None

    def get_status(self) -> TargetStatus:
        ver = self.get_cli_version()
        bin_p = self.get_binary_path()
        if not self.path.is_file():
            return TargetStatus(
                installed=self.detect(),
                active_type="none",
                active_name="-",
                config_path=str(self.path),
                cli_version=ver,
                binary_path=bin_p,
            )
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
            env = data.get("env", {}) if isinstance(data, dict) else {}
            base_url = env.get("ANTHROPIC_BASE_URL")
            model = env.get("ANTHROPIC_MODEL")
            if base_url:
                active_name = str(env.get("XPX_PROVIDER_NAME") or base_url)
                return TargetStatus(
                    installed=True,
                    active_type="provider",
                    active_name=active_name,
                    active_model=model,
                    config_path=str(self.path),
                    cli_version=ver,
                    binary_path=bin_p,
                )
            return TargetStatus(
                installed=True,
                active_type="official",
                active_name="anthropic",
                active_model=model,
                config_path=str(self.path),
                cli_version=ver,
                binary_path=bin_p,
            )
        except Exception as exc:
            return TargetStatus(
                installed=True,
                active_type="error",
                active_name=f"read error: {exc}",
                config_path=str(self.path),
                cli_version=ver,
                binary_path=bin_p,
            )

    def apply(self, spec: MergedProviderSpec) -> None:
        ensure_private_dir(self.path.parent)
        data: dict[str, Any] = {}
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except Exception as exc:
                raise SwitchError(f"unable to parse {self.path}: {exc}") from exc

        env = data.setdefault("env", {})
        if not isinstance(env, dict):
            env = {}
            data["env"] = env

        # Anthropic SDK appends /v1/messages to baseURL.
        # Strip trailing /v1 to avoid /v1/v1/messages.
        base_url = spec.base_url.rstrip("/")
        if base_url.endswith("/v1"):
            base_url = base_url[:-3]

        env["ANTHROPIC_BASE_URL"] = base_url
        env["ANTHROPIC_AUTH_TOKEN"] = spec.api_key
        env["ANTHROPIC_API_KEY"] = spec.api_key
        env["XPX_PROVIDER_NAME"] = spec.name
        if spec.model:
            env["ANTHROPIC_MODEL"] = spec.model
            env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = spec.model
            env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = spec.model
            env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = spec.model
            env["ANTHROPIC_SUBAGENT_MODEL"] = spec.model
            env["CLAUDE_CODE_SUBAGENT_MODEL"] = spec.model

        data.pop("effortLevel", None)
        env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)

        raw_json = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        atomic_write_bytes(self.path, raw_json.encode("utf-8"))

    def refresh_catalog(self, provider_name: str | None = None) -> bool:
        if not self.path.is_file():
            return False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            env = data.get("env")
            if not isinstance(env, dict):
                return False
            base_url = env.get("ANTHROPIC_BASE_URL")
            if not base_url:
                return False
            active_pv = env.get("XPX_PROVIDER_NAME")
            if provider_name and active_pv and provider_name != active_pv:
                return False

            pv_name = provider_name or active_pv
            if pv_name:
                from lib.xpx.store.provider_store import ProviderStore

                pv = ProviderStore().get(pv_name)
                if pv and pv.default_model:
                    default_model = pv.default_model
                    env["ANTHROPIC_MODEL"] = default_model
                    env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = default_model
                    env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = default_model
                    env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = default_model
                    env["ANTHROPIC_SUBAGENT_MODEL"] = default_model
                    env["CLAUDE_CODE_SUBAGENT_MODEL"] = default_model
                    raw_json = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                    atomic_write_bytes(self.path, raw_json.encode("utf-8"))
                    return True
            return False
        except Exception:
            return False

    def clear(self) -> None:
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                env = data.get("env") if isinstance(data, dict) else None
                if isinstance(env, dict):
                    for key in [
                        "ANTHROPIC_BASE_URL",
                        "ANTHROPIC_AUTH_TOKEN",
                        "ANTHROPIC_API_KEY",
                        "XPX_PROVIDER_NAME",
                        "ANTHROPIC_MODEL",
                        "ANTHROPIC_DEFAULT_OPUS_MODEL",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL",
                        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                        "ANTHROPIC_SUBAGENT_MODEL",
                        "CLAUDE_CODE_SUBAGENT_MODEL",
                        "CLAUDE_CODE_EFFORT_LEVEL",
                    ]:
                        env.pop(key, None)
                    data.pop("effortLevel", None)
                    raw_json = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                    atomic_write_bytes(self.path, raw_json.encode("utf-8"))
            except Exception as exc:
                raise SwitchError(f"unable to reset {self.path}: {exc}") from exc

    def ping(
        self, prompt: str, timeout: int, spec: MergedProviderSpec | None = None
    ) -> tuple[bool, str]:
        # `claude -p` is the non-interactive form. `--no-session-persistence`
        # keeps a probe out of ~/.claude/projects, which `--resume` reads.
        if spec is not None:
            return False, (
                "provider-scoped deep test is not supported for claude; "
                f"run 'xpx apply claude {spec.name}' first, then "
                "'xpx test --deep --target claude'"
            )
        cmd = ["claude", "-p", "--no-session-persistence", prompt]
        return run_probe_command(cmd, timeout)

    def refresh_daemon(self, force: bool = False) -> tuple[bool, str]:
        bin_path = self.get_binary_path()
        if not bin_path:
            return False, ""

        try:
            res = subprocess.run(
                [bin_path, "agents", "--json"],
                capture_output=True,
                text=True,
                timeout=1.5,
                env=sanitize_subprocess_env(),
            )
            if res.returncode == 0:
                agents = json.loads(res.stdout or "[]")
                if isinstance(agents, list) and len(agents) > 0:
                    if not force:
                        return (
                            False,
                            f"Detected {len(agents)} active claude "
                            "background session(s); kept existing sessions intact.",
                        )
                    respawn_res = subprocess.run(
                        [bin_path, "respawn", "--all"],
                        capture_output=True,
                        text=True,
                        timeout=3.0,
                        env=sanitize_subprocess_env(),
                    )
                    if respawn_res.returncode == 0:
                        return (
                            True,
                            f"Respawned {len(agents)} claude background session(s).",
                        )
        except Exception:
            pass

        return False, ""

    @contextmanager
    def ephemeral_run_context(
        self,
        *,
        spec: MergedProviderSpec | None = None,
        account: Any | None = None,
        share_session: bool = False,
        keep_tmp: bool = False,
    ) -> Iterator[EphemeralLaunchSpec]:
        if spec is None:
            raise SwitchError("provider specification required for claude")

        tmp_root = make_ephemeral_dir("xpx-run-claude-")
        try:
            env = dict(os.environ)
            env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)

            if share_session:
                settings_file = tmp_root / "settings.json"
                ClaudeAdapter(settings_path=settings_file).apply(spec)
                cmd_prefix = [self.binary_name, "--settings", str(settings_file)]
            else:
                tmp_cfg_dir = tmp_root / "claude-config"
                ensure_private_dir(tmp_cfg_dir)
                symlink_dir_entries(
                    self.path.parent,
                    tmp_cfg_dir,
                    exclude={"settings.json", "projects", "history.jsonl"},
                )
                settings_file = tmp_cfg_dir / "settings.json"
                if self.path.is_file():
                    with suppress(OSError):
                        shutil.copy2(self.path, settings_file)
                ClaudeAdapter(settings_path=settings_file).apply(spec)
                env["CLAUDE_CONFIG_DIR"] = str(tmp_cfg_dir)
                cmd_prefix = [self.binary_name]

            generated = json.loads(settings_file.read_text(encoding="utf-8"))
            gen_env = generated.get("env")
            if isinstance(gen_env, dict):
                for k, v in gen_env.items():
                    if isinstance(k, str) and isinstance(v, str):
                        env[k] = v

            yield EphemeralLaunchSpec(
                binary=self.binary_name,
                cmd_prefix=cmd_prefix,
                env=env,
                temp_dir=tmp_root,
            )
        finally:
            cleanup_ephemeral_dir(tmp_root, keep=keep_tmp)
