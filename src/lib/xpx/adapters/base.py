from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lib.common.common_store import (
    chmod_if_supported,
    ensure_private_dir,
    sanitize_subprocess_env,
)
from lib.common.errors import SwitchError


def normalize_input_modalities(
    modalities: Sequence[str] | None,
    allowed: tuple[str, ...],
) -> list[str]:
    """Filter and deduplicate input modalities, keeping 'text' first."""
    allowed_set = set(allowed)
    cleaned: list[str] = []
    for mod in modalities or ():
        if not isinstance(mod, str):
            continue
        norm = mod.strip().lower()
        if norm in allowed_set and norm not in cleaned:
            cleaned.append(norm)
    if "text" not in cleaned:
        cleaned.insert(0, "text")
    elif cleaned[0] != "text":
        cleaned.remove("text")
        cleaned.insert(0, "text")
    return cleaned


def find_node_package_manager() -> str | None:
    """Detect available Node package manager (npm, pnpm, or bun)."""
    for pm in ("npm", "pnpm", "bun"):
        if shutil.which(pm):
            return pm
    return None


# Lines that agent CLIs emit at startup and that never describe probe outcome.
_NOISE_PREFIXES = (
    "warning:",
    "warn:",
    "deprecationwarning:",
    "note:",
)


def _strip_noise(text: str) -> str:
    """Drop startup warnings so the real answer/error is what gets reported."""
    kept = [
        line
        for line in text.splitlines()
        if line.strip() and not line.strip().lower().startswith(_NOISE_PREFIXES)
    ]
    return "\n".join(kept).strip()


def run_probe_command(
    cmd: list[str],
    timeout: int,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Run an end-to-end agent probe and normalize the result.

    Shared by every adapter's `ping` so the edge cases stay consistent:
    timeouts and spawn failures become readable messages instead of leaking
    raw exceptions, output is decoded defensively, and stderr is only used
    when the CLI printed nothing on stdout (agent CLIs emit startup warnings
    there, which must not be mistaken for the model's answer).
    """
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env=sanitize_subprocess_env(env),
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    except FileNotFoundError:
        return False, f"{cmd[0]} not found on PATH"
    except Exception as exc:
        return False, str(exc)

    stdout = _strip_noise(proc.stdout or "")
    stderr = _strip_noise(proc.stderr or "")
    if proc.returncode == 0:
        return True, stdout or stderr
    return False, stderr or stdout or f"exited with code {proc.returncode}"


def count_active_cli_instances(
    binary_name: str, daemon_patterns: list[str] | None = None
) -> int:
    """Count running interactive CLI instances of binary_name."""
    if not binary_name:
        return 0
    patterns = daemon_patterns or []
    my_pid = os.getpid()
    parent_pid = os.getppid()
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid,args"],
            capture_output=True,
            text=True,
            timeout=1.5,
            env=sanitize_subprocess_env(),
        )
        count = 0
        for line in res.stdout.splitlines()[1:]:
            parts = line.strip().split(None, 1)
            if not parts or len(parts) < 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid in (my_pid, parent_pid):
                continue
            cmdline = parts[1]
            if "xpx" in cmdline or "pytest" in cmdline:
                continue
            cmd_tokens = cmdline.split()
            if not cmd_tokens:
                continue
            first_cmd = cmd_tokens[0]
            matches_binary = (
                first_cmd == binary_name
                or first_cmd.endswith("/" + binary_name)
                or any(
                    t == binary_name or t.endswith("/" + binary_name)
                    for t in cmd_tokens[:3]
                )
            )
            if not matches_binary:
                continue
            if any(dp in cmdline for dp in patterns):
                continue
            count += 1
        return count
    except Exception:
        return 0


@dataclass
class TargetStatus:
    """Current status of a target client for reporting in xpx status."""

    installed: bool
    active_type: str  # "provider" | "account" | "official" | "none"
    active_name: str
    active_model: str | None = None
    config_path: str = ""
    extra_summary: str = ""
    cli_version: str | None = None
    binary_path: str | None = None


@dataclass
class MergedProviderSpec:
    """Merged configuration from universal base + target overrides + CLI ad-hoc."""

    name: str
    base_url: str
    api_key: str
    protocol: str = "openai"
    model: str | None = None
    effort: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    fast: bool | None = None
    wire_api: str | None = None
    web_search: bool | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class EphemeralLaunchSpec:
    """Launch specification for an isolated temporary agent run."""

    binary: str
    cmd_prefix: list[str]
    env: dict[str, str]
    temp_dir: Path | None = None
    notes: list[str] = field(default_factory=list)


def make_ephemeral_dir(prefix: str) -> Path:
    """Create a private (0700) temporary directory for an ephemeral run."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    chmod_if_supported(path, 0o700)
    return path


def _is_windows_directory_junction(path: Path) -> bool:
    if sys.platform != "win32":
        return False
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            return bool(isjunction(path))
        except OSError:
            return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISDIR(st.st_mode) and bool(attrs & reparse)


def _remove_tree_without_following_junctions(path: Path) -> None:
    if path.is_symlink():
        with suppress(OSError):
            path.unlink(missing_ok=True)
        return
    if _is_windows_directory_junction(path):
        with suppress(OSError):
            path.rmdir()
        return
    if path.is_dir():
        try:
            entries = list(path.iterdir())
        except OSError:
            return
        for entry in entries:
            _remove_tree_without_following_junctions(entry)
        with suppress(OSError):
            path.rmdir()
        return
    with suppress(OSError):
        path.unlink(missing_ok=True)


def cleanup_ephemeral_dir(path: Path | None, *, keep: bool = False) -> None:
    """Remove an ephemeral directory unless retention was requested."""
    if path is None or keep:
        return
    if sys.platform == "win32":
        # Older Python versions may follow directory junctions during rmtree,
        # which could delete real user data linked into the ephemeral home.
        _remove_tree_without_following_junctions(path)
        return
    shutil.rmtree(path, ignore_errors=True)


def _create_windows_junction(src: Path, dst: Path) -> bool:
    """Create a directory junction on Windows without needing symlink rights."""
    if sys.platform != "win32":
        return False
    try:
        import _winapi
    except ImportError:
        return False
    create_junction = getattr(_winapi, "CreateJunction", None)
    if create_junction is None:
        return False
    try:
        create_junction(os.path.abspath(src), os.path.abspath(dst))
    except OSError:
        return False
    return True


def _is_ancestor_or_same(ancestor: Path, descendant: Path) -> bool:
    """Return True when descendant is inside (or equal to) ancestor."""
    try:
        anc = ancestor.resolve()
        desc = descendant.resolve()
    except OSError:
        return False
    return desc == anc or desc.is_relative_to(anc)


def symlink_dir_entries(
    src_dir: Path,
    dst_dir: Path,
    *,
    exclude: set[str] | frozenset[str] = frozenset(),
    exclude_prefixes: tuple[str, ...] = (),
    allow_dir_copy: bool = True,
) -> None:
    """Overlay entries from src_dir into dst_dir, skipping excluded names.

    Symlinks are preferred. On Windows, directory junctions and file hard links
    are used as privilege-free fallbacks, and directory trees are only copied
    when ``allow_dir_copy`` is true and the copy cannot recurse into itself.
    """
    if not src_dir.is_dir():
        return
    ensure_private_dir(dst_dir)
    for entry in src_dir.iterdir():
        name = entry.name
        if name in exclude or any(name.startswith(p) for p in exclude_prefixes):
            continue
        dst = dst_dir / name
        if os.path.lexists(dst):
            continue
        try:
            is_dir = entry.is_dir()
        except OSError:
            # Windows exposes legacy compatibility junctions (such as
            # "Application Data") that can raise PermissionError on stat.
            continue
        try:
            dst.symlink_to(entry, target_is_directory=is_dir)
            continue
        except OSError:
            pass
        if is_dir:
            if _is_ancestor_or_same(entry, dst_dir):
                continue
            if _create_windows_junction(entry, dst):
                continue
            if allow_dir_copy:
                with suppress(OSError):
                    shutil.copytree(entry, dst, symlinks=True)
            continue
        try:
            is_file = entry.is_file()
        except OSError:
            is_file = False
        if not is_file:
            continue
        try:
            os.link(entry, dst)
        except OSError:
            with suppress(OSError):
                shutil.copy2(entry, dst)


class TargetAdapter(ABC):
    """Abstract base class for all target client adapters."""

    name: str
    display_name: str
    binary_name: str = ""
    package_name: str | None = None
    install_guide: str = ""
    supported_protocols: list[str] = ["openai"]
    supports_fast: bool = False
    supports_web_search: bool = False
    supports_wire_api: bool = False
    supports_ephemeral_run: bool = False

    def get_binary_path(self) -> str | None:
        """Locate executable binary for this agent CLI."""
        if not self.binary_name:
            return None
        return shutil.which(self.binary_name)

    def get_cli_version(self) -> str | None:
        """Extract semantic version of the installed CLI binary."""
        if hasattr(self, "_cached_cli_version"):
            return self._cached_cli_version

        bin_path = self.get_binary_path()
        if not bin_path:
            self._cached_cli_version = None
            return None

        try:
            res = subprocess.run(
                [bin_path, "--version"],
                capture_output=True,
                text=True,
                timeout=1.5,
                env=sanitize_subprocess_env(),
            )
            out = (res.stdout or res.stderr or "").strip()
            match = re.search(r"(\d+\.\d+\.\d+(?:-[\w\.]+)?|\d+\.\d+)", out)
            if match:
                self._cached_cli_version = f"v{match.group(1)}"
            else:
                self._cached_cli_version = out.splitlines()[0][:15] if out else None
        except Exception:
            self._cached_cli_version = None

        return self._cached_cli_version

    def install(self, dry_run: bool = False) -> tuple[bool, str]:
        """Install this agent CLI."""
        if self.package_name:
            pm = find_node_package_manager()
            if not pm:
                return (
                    False,
                    "Node.js package manager (npm / pnpm / bun) not found. "
                    "Please install Node.js first: https://nodejs.org",
                )
            cmd = [pm, "install", "-g", self.package_name]
            if dry_run:
                return True, f"would execute: {' '.join(cmd)}"
            try:
                res = subprocess.run(cmd, env=sanitize_subprocess_env(), check=False)
                if res.returncode == 0:
                    if hasattr(self, "_cached_cli_version"):
                        delattr(self, "_cached_cli_version")
                    return (
                        True,
                        f"Successfully installed {self.display_name} via {pm}.",
                    )
                return False, f"{pm} install exited with code {res.returncode}"
            except Exception as exc:
                return False, str(exc)

        if self.install_guide:
            return True, self.install_guide

        return (
            False,
            f"Automated installation not configured for {self.display_name}.",
        )

    def update(self, dry_run: bool = False) -> tuple[bool, str]:
        """Update this agent CLI to the latest version."""
        bin_path = self.get_binary_path()
        native_cmds: dict[str, list[str]] = {
            "codex": [bin_path or "codex", "update"],
            "claude": [bin_path or "claude", "update"],
            "opencode": [bin_path or "opencode", "upgrade"],
            "agy": [bin_path or "agy", "update"],
            "pi": [bin_path or "pi", "update"],
        }
        if bin_path and self.binary_name in native_cmds:
            cmd = native_cmds[self.binary_name]
            if dry_run:
                return True, f"would execute: {' '.join(cmd)}"
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    env=sanitize_subprocess_env(),
                    check=False,
                )
                if res.returncode == 0:
                    if hasattr(self, "_cached_cli_version"):
                        delattr(self, "_cached_cli_version")
                    return (
                        True,
                        f"Successfully updated {self.display_name} via native update.",
                    )
            except Exception:
                pass

        if self.package_name:
            pm = find_node_package_manager()
            if not pm:
                return (
                    False,
                    "Node.js package manager (npm / pnpm / bun) not found. "
                    "Please install Node.js first: https://nodejs.org",
                )
            cmd = [pm, "install", "-g", f"{self.package_name}@latest"]
            if dry_run:
                return True, f"would execute: {' '.join(cmd)}"
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    env=sanitize_subprocess_env(),
                    check=False,
                )
                if res.returncode == 0:
                    if hasattr(self, "_cached_cli_version"):
                        delattr(self, "_cached_cli_version")
                    return (
                        True,
                        f"Successfully updated {self.display_name} via {pm}.",
                    )
                return False, f"{pm} update exited with code {res.returncode}"
            except Exception as exc:
                return False, str(exc)

        if self.install_guide:
            return True, self.install_guide

        return False, f"Automated update not configured for {self.display_name}."

    @abstractmethod
    def detect(self) -> bool:
        """Check whether the client is installed or configured on this machine."""
        pass

    @abstractmethod
    def get_status(self) -> TargetStatus:
        """Read native configuration to determine activation state."""
        pass

    @abstractmethod
    def apply(self, spec: MergedProviderSpec) -> None:
        """Render and atomically write configuration to native client files."""
        pass

    @abstractmethod
    def clear(self) -> None:
        """Reset the client to official/default state or clear credentials."""
        pass

    @abstractmethod
    def ping(
        self, prompt: str, timeout: int, spec: MergedProviderSpec | None = None
    ) -> tuple[bool, str]:
        """Invoke the client executable for an end-to-end question/answer probe.

        When `spec` is provided the probe must exercise *that* provider rather
        than whatever the client currently has configured, and it must not
        modify the user's real configuration. Adapters that cannot redirect a
        single request return a clear "unsupported" result instead of silently
        probing the wrong provider.

        Returns (success, stdout/summary or error message).
        """
        pass

    @contextmanager
    def ephemeral_run_context(
        self,
        *,
        spec: MergedProviderSpec | None = None,
        account: Any | None = None,
        share_session: bool = False,
        keep_tmp: bool = False,
    ) -> Iterator[EphemeralLaunchSpec]:
        """Prepare an isolated temporary environment for launching this agent."""
        raise SwitchError(
            f"target client '{self.name}' does not support ephemeral 'xpx run'"
        )
        yield  # pragma: no cover

    def _probe_env_for_spec(
        self, spec: MergedProviderSpec | None
    ) -> dict[str, str] | None:
        """Return extra env vars that point the client at `spec` for one run.

        Returning None means this adapter has no isolation mechanism, so a
        provider-scoped probe cannot be honored safely.
        """
        return None

    def refresh_catalog(self, provider_name: str | None = None) -> bool:
        """Refresh model catalog in native files if this client is active."""
        return False

    def refresh_daemon(self, force: bool = False) -> tuple[bool, str]:
        """Refresh or reload background daemon if active and idle.

        Returns (refreshed: bool, message: str).
        When active interactive sessions exist and force=False,
        returns (False, busy_message) to protect ongoing work.
        """
        return False, ""
