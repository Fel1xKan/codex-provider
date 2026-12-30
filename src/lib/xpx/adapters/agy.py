from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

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

AGY_KEYCHAIN_SERVICE = "gemini"
AGY_KEYCHAIN_ACCOUNT_UNIFIED = "antigravity-unified"
AGY_KEYCHAIN_ACCOUNT_LEGACY = "antigravity"
GO_KEYRING_B64_PREFIX = "go-keyring-base64:"
AGY_FORCE_FILE_ENV = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"


def _is_unified_token(token_data: dict[str, Any]) -> bool:
    return (
        isinstance(token_data.get("token"), dict)
        or "auth_method" in token_data
        or "scope_set" in token_data
    )


def _extract_email_from_token(data: dict[str, Any]) -> str:
    candidates: list[Any] = [data.get("id_token")]
    nested = data.get("token")
    if isinstance(nested, dict):
        candidates.append(nested.get("id_token"))
    for id_token in candidates:
        if isinstance(id_token, str) and id_token:
            claims = parse_jwt_claims(id_token)
            if claims:
                email = claims.get("email", "")
                if isinstance(email, str) and email:
                    return email
    return ""


def _encode_go_keyring_secret(payload: bytes) -> str:
    return GO_KEYRING_B64_PREFIX + base64.b64encode(payload).decode("ascii")


def _decode_go_keyring_secret(raw: str) -> str:
    stripped = raw.strip()
    if stripped.startswith(GO_KEYRING_B64_PREFIX):
        encoded = stripped[len(GO_KEYRING_B64_PREFIX) :]
        return base64.b64decode(encoded).decode("utf-8")
    return stripped


def _macos_keychain_read(service: str, account: str) -> dict[str, Any] | None:
    if sys.platform != "darwin":
        return None
    try:
        res = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            text=True,
            timeout=5.0,
            env=sanitize_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    try:
        decoded = _decode_go_keyring_secret(res.stdout)
        data = json.loads(decoded)
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _macos_keychain_delete(service: str, account: str) -> None:
    if sys.platform != "darwin":
        return
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["security", "delete-generic-password", "-s", service, "-a", account],
            capture_output=True,
            text=True,
            timeout=5.0,
            env=sanitize_subprocess_env(),
        )


def _macos_keychain_write(service: str, account: str, payload: bytes) -> bool:
    if sys.platform != "darwin":
        return False
    encoded = _encode_go_keyring_secret(payload)
    cmd_line = f'add-generic-password -U -s "{service}" -a "{account}" -w "{encoded}"\n'
    env = sanitize_subprocess_env()
    try:
        res = subprocess.run(
            ["security", "-i"],
            input=cmd_line,
            capture_output=True,
            text=True,
            timeout=5.0,
            env=env,
        )
        if res.returncode == 0:
            return True
        _macos_keychain_delete(service, account)
        retry = subprocess.run(
            ["security", "-i"],
            input=cmd_line,
            capture_output=True,
            text=True,
            timeout=5.0,
            env=env,
        )
        return retry.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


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

    @property
    def unified_token_path(self) -> Path:
        return self.cli_dir_path / "antigravity-oauth-token-unified"

    @property
    def unified_standalone_token_path(self) -> Path:
        return self.cli_dir_path / "jetski-standalone-oauth-token-unified"

    def _should_use_macos_keychain(self) -> bool:
        return (
            sys.platform == "darwin"
            and self._cli_dir is None
            and not os.environ.get("AGY_CLI_DIR")
            and not os.environ.get("AGY_HOME")
        )

    def read_active_token(self) -> tuple[dict[str, Any] | None, str]:
        if self._should_use_macos_keychain():
            for acct in (AGY_KEYCHAIN_ACCOUNT_UNIFIED, AGY_KEYCHAIN_ACCOUNT_LEGACY):
                data = _macos_keychain_read(AGY_KEYCHAIN_SERVICE, acct)
                if data is not None:
                    return data, f"macOS Keychain ({AGY_KEYCHAIN_SERVICE}/{acct})"

        for path in (
            self.unified_token_path,
            self.token_path,
            self.unified_standalone_token_path,
            self.standalone_token_path,
        ):
            if path.is_file():
                raw = path.read_text(encoding="utf-8")
                data = json.loads(raw)
                if isinstance(data, dict):
                    return data, str(path)
                raise ValueError(f"expected JSON object in {path}")

        return None, str(self.token_path)

    def detect(self) -> bool:
        return self.cli_dir_path.is_dir() or shutil.which("agy") is not None

    def get_status(self) -> TargetStatus:
        ver = self.get_cli_version()
        bin_p = self.get_binary_path()
        try:
            data, source = self.read_active_token()
        except Exception as exc:
            return TargetStatus(
                installed=True,
                active_type="error",
                active_name=f"read error: {exc}",
                config_path=str(self.token_path),
                cli_version=ver,
                binary_path=bin_p,
            )
        if data is None:
            return TargetStatus(
                installed=self.detect(),
                active_type="none",
                active_name="-",
                config_path=source,
                cli_version=ver,
                binary_path=bin_p,
            )
        email = _extract_email_from_token(data)
        return TargetStatus(
            installed=True,
            active_type="account",
            active_name=email or "google-oauth",
            config_path=source,
            extra_summary=f"Identity: {email}" if email else "",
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
        if _is_unified_token(account.token_data):
            atomic_write_bytes(
                self.unified_token_path,
                payload,
                secret=True,
                mode=SECRET_FILE_MODE,
            )
            atomic_write_bytes(
                self.unified_standalone_token_path,
                payload,
                secret=True,
                mode=SECRET_FILE_MODE,
            )
            inner = (
                account.token_data.get("token")
                if isinstance(account.token_data.get("token"), dict)
                else account.token_data
            )
            legacy_payload = (
                json.dumps(inner, indent=2, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            atomic_write_bytes(
                self.token_path,
                legacy_payload,
                secret=True,
                mode=SECRET_FILE_MODE,
            )
            atomic_write_bytes(
                self.standalone_token_path,
                legacy_payload,
                secret=True,
                mode=SECRET_FILE_MODE,
            )
            if self._should_use_macos_keychain():
                _macos_keychain_write(
                    AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_UNIFIED, payload
                )
                _macos_keychain_delete(
                    AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_LEGACY
                )
        else:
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
            for stale in (
                self.unified_token_path,
                self.unified_standalone_token_path,
            ):
                if stale.is_file():
                    with suppress(OSError):
                        stale.unlink()
            if self._should_use_macos_keychain():
                _macos_keychain_delete(
                    AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_UNIFIED
                )
                _macos_keychain_write(
                    AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_LEGACY, payload
                )

    def clear(self) -> None:
        if self.token_path.is_file():
            try:
                self.token_path.unlink()
            except OSError as exc:
                raise SwitchError(f"unable to remove {self.token_path}: {exc}") from exc
        for extra in (
            self.standalone_token_path,
            self.unified_token_path,
            self.unified_standalone_token_path,
        ):
            if extra.is_file():
                with suppress(OSError):
                    extra.unlink()
        if self._should_use_macos_keychain():
            _macos_keychain_delete(AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_UNIFIED)
            _macos_keychain_delete(AGY_KEYCHAIN_SERVICE, AGY_KEYCHAIN_ACCOUNT_LEGACY)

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
                "antigravity-oauth-token-unified",
                "jetski-standalone-oauth-token",
                "jetski-standalone-oauth-token-unified",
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
            env[AGY_FORCE_FILE_ENV] = "1"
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
