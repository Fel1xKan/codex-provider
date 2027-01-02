from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from lib.common.common_store import sanitize_subprocess_env
from lib.common.errors import SwitchError
from lib.xpx.adapters.agy import AGY_FORCE_FILE_ENV


def login() -> dict[str, Any]:
    """Initiate an interactive Antigravity CLI login session.

    Returns extracted token data.
    """
    agy_binary = shutil.which("agy") or shutil.which("antigravity")
    if not agy_binary:
        raise SwitchError(
            "'agy' or 'antigravity' binary not found on PATH; "
            "please install Antigravity CLI first"
        )

    with tempfile.TemporaryDirectory(prefix="agy_login_") as temp_dir:
        env = sanitize_subprocess_env()
        env["HOME"] = temp_dir
        if sys.platform == "win32":
            env["USERPROFILE"] = temp_dir
        env[AGY_FORCE_FILE_ENV] = "1"

        print(f"initiating login session via {agy_binary}...")
        try:
            proc = subprocess.run(
                [agy_binary, "--dangerously-skip-permissions"],
                env=env,
                check=False,
            )
        except Exception as exc:
            raise SwitchError(f"failed to launch login process: {exc}") from exc

        if proc.returncode != 0:
            raise SwitchError("login session was cancelled or failed")

        cli_dir = Path(temp_dir) / ".gemini" / "antigravity-cli"
        token_path = next(
            (
                cand
                for cand in (
                    cli_dir / "antigravity-oauth-token-unified",
                    cli_dir / "antigravity-oauth-token",
                    cli_dir / "jetski-standalone-oauth-token-unified",
                    cli_dir / "jetski-standalone-oauth-token",
                    Path(temp_dir) / "antigravity-oauth-token",
                )
                if cand.exists()
            ),
            None,
        )

        if token_path is None:
            raise SwitchError("no OAuth token was generated during login session")

        try:
            return json.loads(token_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise SwitchError(f"invalid token generated: {exc}") from exc
