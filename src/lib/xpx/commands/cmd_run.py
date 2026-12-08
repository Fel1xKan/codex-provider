"""Ephemeral isolated agent launch command (`xpx run`)."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from typing import Any

from lib.common.common_store import sanitize_subprocess_env
from lib.common.errors import SwitchError
from lib.xpx.adapters.registry import get_adapter
from lib.xpx.commands.cmd_apply import (
    _check_target_compatibility,
    build_merged_spec,
    parse_provider_and_model,
)
from lib.xpx.store.account_store import AccountStore
from lib.xpx.store.provider_store import ProviderStore
from lib.xpx.store.state_store import StateStore

_SECRET_KEY_FRAGMENTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def _parse_env_overrides(raw_envs: list[str] | None) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in raw_envs or ():
        if "=" not in item:
            raise SwitchError(
                f"invalid --env value '{item}'; expected KEY=VALUE format"
            )
        key, value = item.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            raise SwitchError(f"invalid --env key in '{item}'")
        overrides[clean_key] = value
    return overrides


def _mask_env_value(key: str, value: str) -> str:
    upper = key.upper()
    if any(frag in upper for frag in _SECRET_KEY_FRAGMENTS):
        if len(value) > 10:
            return f"{value[:4]}...{value[-4:]}"
        return "***"
    return value


def _print_dry_run(
    *,
    target: str,
    profile_label: str,
    share_session: bool,
    keep_tmp: bool,
    temp_dir: Any,
    launch_env: dict[str, str],
    cmd: list[str],
) -> None:
    print(f"Dry run for '{target}' ({profile_label}):")
    print(f"  share_session: {share_session}")
    if temp_dir is not None:
        print(f"  temp_dir:      {temp_dir} (keep_tmp={keep_tmp})")

    changed_keys = sorted(
        k
        for k, v in launch_env.items()
        if k not in os.environ or os.environ.get(k) != v
    )
    if changed_keys:
        print("  env overrides:")
        for key in changed_keys:
            print(f"    {key}={_mask_env_value(key, launch_env[key])}")

    print(f"  command:       {shlex.join(cmd)}")


def run_ephemeral(args: Any) -> int:
    target = str(getattr(args, "target", "") or "").strip().lower()
    if not target:
        raise SwitchError("target client required (e.g. 'xpx run pi <provider>')")

    adp = get_adapter(target)
    if not getattr(adp, "supports_ephemeral_run", False):
        raise SwitchError(
            f"target client '{target}' does not support ephemeral 'xpx run'"
        )

    profile = getattr(args, "profile", None)
    account_name = getattr(args, "account", None)
    explicit_model = getattr(args, "model", None)
    share_session = bool(getattr(args, "share_session", False))
    keep_tmp = bool(getattr(args, "keep_tmp", False))
    dry_run = bool(getattr(args, "dry_run", False))
    agent_args = list(getattr(args, "agent_args", None) or [])
    env_overrides = _parse_env_overrides(getattr(args, "env", None))

    if account_name or hasattr(adp, "apply_account"):
        chosen_account = account_name or profile
        if not chosen_account:
            raise SwitchError(
                f"account name required for target '{target}' "
                f"(e.g. 'xpx run {target} <account>')"
            )
        if not hasattr(adp, "apply_account"):
            raise SwitchError(
                f"target client '{target}' does not use OAuth accounts; "
                "pass a provider instead"
            )
        _check_target_compatibility(adp, target, args)
        account = AccountStore().require(target, chosen_account)
        spec = None
        profile_label = f"account: {account.name}"
    else:
        pv, model = parse_provider_and_model(
            profile,
            explicit_model,
            target,
            StateStore(),
            ProviderStore(),
        )
        _check_target_compatibility(adp, target, args, provider_protocol=pv.protocol)
        spec, _ = build_merged_spec(pv, target, model, args)
        account = None
        model_suffix = f", model: {spec.model}" if spec.model else ""
        profile_label = f"provider: {spec.name}{model_suffix}"

    with adp.ephemeral_run_context(
        spec=spec,
        account=account,
        share_session=share_session,
        keep_tmp=keep_tmp,
    ) as launch:
        launch.env = sanitize_subprocess_env(launch.env)
        launch.env.update(env_overrides)
        cmd = [*launch.cmd_prefix, *agent_args]

        if dry_run:
            _print_dry_run(
                target=target,
                profile_label=profile_label,
                share_session=share_session,
                keep_tmp=keep_tmp,
                temp_dir=launch.temp_dir,
                launch_env=launch.env,
                cmd=cmd,
            )
            return 0

        binary = cmd[0]
        if not shutil.which(binary, path=launch.env.get("PATH")):
            raise SwitchError(
                f"'{binary}' not found on PATH; run 'xpx agent install {target}'"
            )

        proc = subprocess.run(cmd, env=launch.env, check=False)
        if keep_tmp and launch.temp_dir is not None:
            print(
                f"ℹ Kept temporary directory: {launch.temp_dir}",
                file=sys.stderr,
            )
        return proc.returncode
