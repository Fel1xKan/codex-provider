from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from lib.common.common_store import (
    atomic_write_bytes,
    ensure_private_dir,
    sanitize_subprocess_env,
)
from lib.common.constants import SECRET_FILE_MODE
from lib.common.errors import SwitchError
from lib.common.jwt_helper import parse_jwt_claims
from lib.xpx.adapters.base import (
    EphemeralLaunchSpec,
    MergedProviderSpec,
    TargetAdapter,
    TargetStatus,
    cleanup_ephemeral_dir,
    count_active_cli_instances,
    make_ephemeral_dir,
    run_probe_command,
    symlink_dir_entries,
)
from lib.xpx.store.account_store import AccountSpec


def get_agy_cli_dir() -> Path:
    override = os.environ.get("AGY_CLI_DIR")
    if override:
        return Path(override)
    override_home = os.environ.get("AGY_HOME")
    if override_home:
        return Path(override_home) / ".gemini" / "antigravity-cli"
    return Path.home() / ".gemini" / "antigravity-cli"


class AgyAdapter(TargetAdapter):
    name = "agy"
    display_name = "Antigravity CLI"
    supported_protocols = ["google-oauth"]
    binary_name = "agy"
    supports_ephemeral_run = True
    install_guide = (
        "Please install Antigravity CLI (AGY) according to your "
        "organization's setup guide."
    )

    def __init__(self, cli_dir: Path | None = None) -> None:
        self._cli_dir = cli_dir

    @property
    def cli_dir_path(self) -> Path:
        return self._cli_dir or get_agy_cli_dir()

    @property
    def token_path(self) -> Path:
        return self.cli_dir_path / "antigravity-oauth-token"

    @property
    def standalone_token_path(self) -> Path:
        return self.cli_dir_path / "jetski-standalone-oauth-token"

    def detect(self) -> bool:
        return self.cli_dir_path.is_dir() or shutil.which("agy") is not None

    def get_status(self) -> TargetStatus:
        ver = self.get_cli_version()
        bin_p = self.get_binary_path()
        if not self.token_path.is_file():
            return TargetStatus(
                installed=self.detect(),
                active_type="none",
                active_name="-",
                config_path=str(self.token_path),
                cli_version=ver,
                binary_path=bin_p,
            )
        try:
            raw = self.token_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            email = ""
            if isinstance(data, dict):
                id_token = data.get("id_token")
                if id_token:
                    claims = parse_jwt_claims(id_token)
                    email = claims.get("email", "")
            return TargetStatus(
                installed=True,
                active_type="account",
                active_name=email or "google-oauth",
                config_path=str(self.token_path),
                extra_summary=f"Identity: {email}" if email else "",
                cli_version=ver,
                binary_path=bin_p,
            )
        except Exception as exc:
            return TargetStatus(
                installed=True,
                active_type="error",
                active_name=f"read error: {exc}",
                config_path=str(self.token_path),
                cli_version=ver,
                binary_path=bin_p,
            )

    def apply(self, spec: MergedProviderSpec) -> None:
        raise SwitchError(
            "Antigravity uses Google OAuth accounts. "
            "Use 'xpx apply agy --account <name>' instead."
        )

    def apply_account(self, account: AccountSpec) -> None:
        ensure_private_dir(self.cli_dir_path)
        payload = (
            json.dumps(account.token_data, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        atomic_write_bytes(
            self.token_path,
            payload,
            secret=True,
            mode=SECRET_FILE_MODE,
        )
        atomic_write_bytes(
            self.standalone_token_path,
            payload,
            secret=True,
            mode=SECRET_FILE_MODE,
        )

    def clear(self) -> None:
        if self.token_path.is_file():
            try:
                self.token_path.unlink()
            except OSError as exc:
                raise SwitchError(f"unable to remove {self.token_path}: {exc}") from exc
        if self.standalone_token_path.is_file():
            with suppress(OSError):
                self.standalone_token_path.unlink()

    def ping(
        self, prompt: str, timeout: int, spec: MergedProviderSpec | None = None
    ) -> tuple[bool, str]:
        # `agy --print` runs a single prompt non-interactively (`--prompt` is an
        # alias for it). Probing with `--version` alone would report OK even when
        # the configured provider cannot serve a request.
        if spec is not None:
            return False, (
                "provider-scoped deep test is not supported for agy; "
                f"run 'xpx apply agy {spec.name}' first, then "
                "'xpx test --deep --target agy'"
            )
        return run_probe_command(["agy", "--print", prompt], timeout)

    def refresh_daemon(self, force: bool = False) -> tuple[bool, str]:
        has_systemd_svc = False
        if shutil.which("systemctl"):
            try:
                res = subprocess.run(
                    [
                        "systemctl",
                        "--user",
                        "is-active",
                        "antigravity-cli-daemon.service",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                    env=sanitize_subprocess_env(),
                )
                if res.returncode == 0 and res.stdout.strip() == "active":
                    has_systemd_svc = True
            except Exception:
                pass

        if not has_systemd_svc:
            return False, ""

        if not force:
            active_count = count_active_cli_instances(
                self.binary_name,
                daemon_patterns=["remote-control", "daemon"],
            )
            if active_count > 0:
                return (
                    False,
                    f"Detected {active_count} active agy instance(s); "
                    "kept existing sessions intact. "
                    "New instances will use updated config.",
                )

        try:
            res = subprocess.run(
                ["systemctl", "--user", "restart", "antigravity-cli-daemon.service"],
                capture_output=True,
                text=True,
                timeout=3.0,
                env=sanitize_subprocess_env(),
            )
            if res.returncode == 0:
                return True, "Refreshed antigravity-cli-daemon service."
        except Exception:
            pass

        return False, ""

    @contextmanager
    def ephemeral_run_context(
        self,
        *,
        spec: MergedProviderSpec | None = None,
        account: AccountSpec | None = None,
        share_session: bool = False,
        keep_tmp: bool = False,
    ) -> Iterator[EphemeralLaunchSpec]:
        if account is None:
            raise SwitchError(
                "Antigravity uses Google OAuth accounts. "
                "Specify an account (e.g. 'xpx run agy <account>')."
            )

        real_home = Path.home()
        tmp_home = make_ephemeral_dir("xpx-run-agy-")
        try:
            symlink_dir_entries(real_home, tmp_home, exclude={".gemini"})
            tmp_gemini = tmp_home / ".gemini"
            ensure_private_dir(tmp_gemini)
            symlink_dir_entries(
                real_home / ".gemini", tmp_gemini, exclude={"antigravity-cli"}
            )

            tmp_cli = tmp_gemini / "antigravity-cli"
            ensure_private_dir(tmp_cli)
            exclude_cli = {
                "antigravity-oauth-token",
                "jetski-standalone-oauth-token",
                "daemon",
                "cli.log",
            }
            if not share_session:
                exclude_cli |= {
                    "conversations",
                    "brain",
                    "history.jsonl",
                    "conversation_summaries.db",
                    "conversation_summaries.db-shm",
                    "conversation_summaries.db-wal",
                }
            symlink_dir_entries(self.cli_dir_path, tmp_cli, exclude=exclude_cli)

            AgyAdapter(cli_dir=tmp_cli).apply_account(account)

            env = dict(os.environ)
            env["HOME"] = str(tmp_home)
            env.pop("AGY_CLI_DIR", None)
            env.pop("AGY_HOME", None)

            yield EphemeralLaunchSpec(
                binary=self.binary_name,
                cmd_prefix=[self.binary_name],
                env=env,
                temp_dir=tmp_home,
            )
        finally:
            cleanup_ephemeral_dir(tmp_home, keep=keep_tmp)
