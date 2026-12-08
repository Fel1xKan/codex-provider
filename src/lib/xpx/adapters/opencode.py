from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import json5

from lib.common.common_store import (
    atomic_write_bytes,
    ensure_private_dir,
    sanitize_subprocess_env,
)
from lib.common.constants import SECRET_FILE_MODE
from lib.common.errors import SwitchError
from lib.xpx.adapters.base import (
    EphemeralLaunchSpec,
    MergedProviderSpec,
    TargetAdapter,
    TargetStatus,
    cleanup_ephemeral_dir,
    count_active_cli_instances,
    make_ephemeral_dir,
    normalize_input_modalities,
    run_probe_command,
    symlink_dir_entries,
)
from lib.xpx.models.catalog import get_consolidated_provider_models
from lib.xpx.store.catalog_store import ModelMetadata

CONFIG_NAMES = (
    "opencode.json",
    "opencode.jsonc",
    "opencode.json5",
    "opencode.config.json",
    "opencode.config.jsonc",
    "opencode.config.json5",
)

DEFAULT_OPENCODE_VARIANT_NAMES = ("low", "medium", "high", "xhigh", "max")
OPENCODE_INPUT_MODALITIES: tuple[str, ...] = ("text", "audio", "image", "video", "pdf")


def _build_models_catalog_payload(
    provider_name: str,
    opencode_models: dict[str, dict[str, Any]],
) -> bytes:
    models_catalog = [
        {
            "id": mid,
            "name": entry.get("name", mid),
            **({"limit": entry["limit"]} if "limit" in entry else {}),
            **({"variants": entry["variants"]} if "variants" in entry else {}),
            **({"modalities": entry["modalities"]} if "modalities" in entry else {}),
            **({"attachment": entry["attachment"]} if "attachment" in entry else {}),
        }
        for mid, entry in opencode_models.items()
    ]
    return (
        json.dumps(
            {"provider": provider_name, "models": models_catalog},
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")


def _normalize_opencode_input_modalities(modalities: list[str] | None) -> list[str]:
    return normalize_input_modalities(modalities, OPENCODE_INPUT_MODALITIES)


def _build_opencode_model_entry(
    meta: ModelMetadata,
    existing_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = (
        dict(existing_entry) if isinstance(existing_entry, dict) else {}
    )

    display_name = meta.display_name or meta.id
    if display_name:
        entry["name"] = display_name

    raw_limit = entry.get("limit")
    limit = dict(raw_limit) if isinstance(raw_limit, dict) else {}
    if meta.context_window and meta.context_window > 0:
        limit["context"] = meta.context_window
    if meta.max_output_tokens and meta.max_output_tokens > 0:
        limit["output"] = meta.max_output_tokens
    if limit:
        entry["limit"] = limit

    raw_variants = entry.get("variants")
    if not isinstance(raw_variants, dict) or not raw_variants:
        levels = meta.supported_reasoning_levels
        active_levels = (
            [lvl for lvl in levels if lvl and str(lvl).lower() != "none"]
            if levels
            else []
        )
        if active_levels:
            entry["variants"] = {
                name: {"reasoningEffort": name} for name in active_levels
            }
        elif levels and len(levels) == 1 and str(levels[0]).lower() == "none":
            entry.pop("variants", None)
        else:
            entry["variants"] = {
                name: {"reasoningEffort": name}
                for name in DEFAULT_OPENCODE_VARIANT_NAMES
            }

    input_mods = _normalize_opencode_input_modalities(meta.input_modalities)
    raw_modalities = entry.get("modalities")
    existing_output = (
        list(raw_modalities.get("output"))
        if isinstance(raw_modalities, dict)
        and isinstance(raw_modalities.get("output"), list)
        and raw_modalities.get("output")
        else ["text"]
    )
    valid_output = [
        str(m).strip().lower()
        for m in existing_output
        if isinstance(m, str) and m.strip().lower() in OPENCODE_INPUT_MODALITIES
    ] or ["text"]
    entry["modalities"] = {
        "input": input_mods,
        "output": valid_output,
    }
    entry["attachment"] = any(m != "text" for m in input_mods)

    return entry


def get_opencode_config_dir() -> Path:
    override = os.environ.get("OPENCODE_CONFIG_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        cand = Path(xdg) / "opencode"
        default_dir = Path.home() / ".config" / "opencode"
        if cand.is_dir() or not default_dir.is_dir():
            return cand
    return Path.home() / ".config" / "opencode"


def get_opencode_data_dir() -> Path:
    override = os.environ.get("OPENCODE_DATA_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        cand = Path(xdg) / "opencode"
        default_dir = Path.home() / ".local" / "share" / "opencode"
        if cand.is_dir() or not default_dir.is_dir():
            return cand
    return Path.home() / ".local" / "share" / "opencode"


class OpenCodeAdapter(TargetAdapter):
    name = "opencode"
    display_name = "OpenCode CLI"
    supported_protocols = ["openai"]
    binary_name = "opencode"
    package_name = "opencode-ai"
    supports_ephemeral_run = True

    def __init__(
        self,
        config_dir: Path | None = None,
        data_dir: Path | None = None,
        models_path: Path | None = None,
    ) -> None:
        self._config_dir = config_dir
        self._data_dir = data_dir
        self._models_path = models_path

    @property
    def config_dir_path(self) -> Path:
        return self._config_dir or get_opencode_config_dir()

    @property
    def data_dir_path(self) -> Path:
        return self._data_dir or get_opencode_data_dir()

    @property
    def models_path(self) -> Path:
        return self._models_path or (self.config_dir_path / "models.json")

    def find_config_file(self) -> Path:
        cdir = self.config_dir_path
        for name in CONFIG_NAMES:
            cand = cdir / name
            if cand.is_file():
                return cand
        return cdir / "opencode.json"

    @property
    def auth_path(self) -> Path:
        return self.data_dir_path / "auth.json"

    def detect(self) -> bool:
        return self.config_dir_path.is_dir() or shutil.which("opencode") is not None

    def get_status(self) -> TargetStatus:
        ver = self.get_cli_version()
        bin_p = self.get_binary_path()
        cfg = self.find_config_file()
        if not cfg.is_file():
            return TargetStatus(
                installed=self.detect(),
                active_type="none",
                active_name="-",
                config_path=str(cfg),
                cli_version=ver,
                binary_path=bin_p,
            )
        try:
            raw = cfg.read_text(encoding="utf-8")
            data = json5.loads(raw)
            if not isinstance(data, dict):
                return TargetStatus(
                    installed=True,
                    active_type="none",
                    active_name="-",
                    config_path=str(cfg),
                    cli_version=ver,
                    binary_path=bin_p,
                )
            model_str = data.get("model", "")
            active_provider = ""
            active_model = None
            if isinstance(model_str, str) and model_str:
                if "/" in model_str:
                    active_provider, active_model = model_str.split("/", 1)
                else:
                    active_provider = model_str
                    active_model = model_str
            if not active_provider:
                # check provider section
                providers = data.get("provider", {})
                if isinstance(providers, dict) and providers:
                    active_provider = next(iter(providers.keys()))
            return TargetStatus(
                installed=True,
                active_type="provider" if active_provider else "none",
                active_name=active_provider or "-",
                active_model=active_model,
                config_path=str(cfg),
                cli_version=ver,
                binary_path=bin_p,
            )
        except Exception as exc:
            return TargetStatus(
                installed=True,
                active_type="error",
                active_name=f"parse error: {exc}",
                config_path=str(cfg),
                cli_version=ver,
                binary_path=bin_p,
            )

    def _generate_opencode_models(
        self,
        provider_name: str,
        applied_model: str | None = None,
        previous_model: str | None = None,
        existing_models: dict[str, Any] | None = None,
    ) -> dict[str, dict[str, Any]]:
        extra_models = (
            list(existing_models.keys())
            if existing_models and isinstance(existing_models, dict)
            else None
        )
        models_map = get_consolidated_provider_models(
            provider_name=provider_name,
            applied_model=applied_model,
            previous_model=previous_model,
            extra_models=extra_models,
        )
        existing = existing_models if isinstance(existing_models, dict) else {}
        result: dict[str, dict[str, Any]] = {}
        for mid in sorted(models_map.keys(), key=lambda s: s.lower()):
            result[mid] = _build_opencode_model_entry(
                models_map[mid], existing.get(mid)
            )
        return result

    def refresh_catalog(self, provider_name: str | None = None) -> bool:
        cfg = self.find_config_file()
        if not cfg.is_file():
            return False
        try:
            data = json5.loads(cfg.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False

            model_str = data.get("model", "")
            active_provider = ""
            current_model: str | None = None
            if isinstance(model_str, str) and model_str:
                if "/" in model_str:
                    active_provider, current_model = model_str.split("/", 1)
                else:
                    active_provider = model_str
                    current_model = model_str
            if not active_provider:
                providers = data.get("provider", {})
                if isinstance(providers, dict) and providers:
                    active_provider = next(iter(providers.keys()))

            if not active_provider:
                return False
            if provider_name and provider_name != active_provider:
                return False

            providers = data.setdefault("provider", {})
            if not isinstance(providers, dict):
                providers = {}
                data["provider"] = providers
            prov_dict = providers.setdefault(active_provider, {})
            if not isinstance(prov_dict, dict):
                prov_dict = {}
                providers[active_provider] = prov_dict

            if "npm" not in prov_dict:
                prov_dict["npm"] = "@ai-sdk/openai-compatible"
            if "name" not in prov_dict:
                prov_dict["name"] = active_provider

            opencode_models = self._generate_opencode_models(
                provider_name=active_provider,
                applied_model=current_model,
                previous_model=None,
                existing_models=prov_dict.get("models"),
            )
            prov_dict["models"] = opencode_models

            atomic_write_bytes(
                cfg,
                (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            )

            atomic_write_bytes(
                self.models_path,
                _build_models_catalog_payload(active_provider, opencode_models),
            )
            return True
        except Exception:
            return False

    def apply(self, spec: MergedProviderSpec) -> None:
        cfg = self.find_config_file()
        ensure_private_dir(cfg.parent)
        data: dict[str, Any] = {}
        previous_model: str | None = None
        if cfg.is_file():
            try:
                loaded = json5.loads(cfg.read_text(encoding="utf-8"))
                data = loaded if isinstance(loaded, dict) else {}
                if isinstance(loaded, dict):
                    raw_model = data.get("model")
                    if isinstance(raw_model, str):
                        previous_model = raw_model
            except Exception as exc:
                raise SwitchError(f"unable to parse {cfg}: {exc}") from exc

        providers = data.setdefault("provider", {})
        if not isinstance(providers, dict):
            providers = {}
            data["provider"] = providers

        prov_dict = providers.setdefault(spec.name, {})
        if not isinstance(prov_dict, dict):
            prov_dict = {}
            providers[spec.name] = prov_dict

        if "npm" not in prov_dict:
            prov_dict["npm"] = "@ai-sdk/openai-compatible"
        if "name" not in prov_dict:
            prov_dict["name"] = spec.name

        options = prov_dict.setdefault("options", {})
        if not isinstance(options, dict):
            options = {}
            prov_dict["options"] = options
        options["baseURL"] = spec.base_url
        options["apiKey"] = spec.api_key

        if spec.headers:
            options["headers"] = dict(spec.headers)

        # Generate and update models for OpenCode
        opencode_models = self._generate_opencode_models(
            provider_name=spec.name,
            applied_model=spec.model,
            previous_model=previous_model,
            existing_models=prov_dict.get("models"),
        )
        prov_dict["models"] = opencode_models

        # Set model
        if spec.model:
            model_val = spec.model
            if not model_val.startswith(f"{spec.name}/"):
                model_val = f"{spec.name}/{model_val}"
            data["model"] = model_val

        atomic_write_bytes(
            cfg, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        )

        # Emit models.json in OpenCode config dir as well
        atomic_write_bytes(
            self.models_path,
            _build_models_catalog_payload(spec.name, opencode_models),
        )

        # Also write auth if data dir exists or needs auth.json
        if self.data_dir_path.is_dir() or spec.api_key:
            ensure_private_dir(self.data_dir_path)
            auth_data: dict[str, Any] = {}
            if self.auth_path.is_file():
                try:
                    auth_data = json.loads(self.auth_path.read_text(encoding="utf-8"))
                    if not isinstance(auth_data, dict):
                        auth_data = {}
                except Exception:
                    auth_data = {}
            auth_data[spec.name] = {"apiKey": spec.api_key}
            atomic_write_bytes(
                self.auth_path,
                (json.dumps(auth_data, indent=2) + "\n").encode("utf-8"),
                secret=True,
                mode=SECRET_FILE_MODE,
            )

    def clear(self) -> None:
        cfg = self.find_config_file()
        if cfg.is_file():
            try:
                data = json5.loads(cfg.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.pop("model", None)
                    atomic_write_bytes(
                        cfg,
                        (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode(
                            "utf-8"
                        ),
                    )
            except Exception as exc:
                raise SwitchError(f"unable to reset {cfg}: {exc}") from exc
        if self.models_path.is_file():
            with contextlib.suppress(OSError):
                self.models_path.unlink()

    def ping(
        self, prompt: str, timeout: int, spec: MergedProviderSpec | None = None
    ) -> tuple[bool, str]:
        # `opencode run` always records a session and 1.19 has no flag to opt
        # out, so point its database at a throwaway file for the probe. This
        # keeps the probe out of the user's real session history and /resume
        # picker while still exercising the full model request path.
        if spec is not None and not spec.model:
            return False, (
                f"provider '{spec.name}' has no model selected; "
                "pass --model or set a default model"
            )

        with tempfile.TemporaryDirectory(prefix="xpx-ping-") as tmp:
            env = dict(os.environ)
            env["OPENCODE_DB"] = str(Path(tmp) / "probe.db")
            cmd = ["opencode", "run"]
            if spec is not None:
                # `-m provider/model` selects the model for this run.
                cmd += ["-m", f"{spec.name}/{spec.model}"]
            cmd.append(prompt)
            return run_probe_command(cmd, timeout, env=env)

    def refresh_daemon(self, force: bool = False) -> tuple[bool, str]:
        state_dir = Path.home() / ".local" / "state" / "opencode"
        service_json = state_dir / "service.json"
        daemon_pid_file = state_dir / "daemon.pid"
        bin_path = self.get_binary_path()

        has_opencode_2_daemon = bool(
            (service_json.is_file() or daemon_pid_file.is_file()) and bin_path
        )

        has_systemd_svc = False
        systemd_svc_name = ""
        if shutil.which("systemctl"):
            for svc in ("opencode.service", "opencode-web.service"):
                try:
                    res = subprocess.run(
                        ["systemctl", "--user", "is-active", svc],
                        capture_output=True,
                        text=True,
                        timeout=1.0,
                        env=sanitize_subprocess_env(),
                    )
                    if res.returncode == 0 and res.stdout.strip() == "active":
                        has_systemd_svc = True
                        systemd_svc_name = svc
                        break
                except Exception:
                    pass

        if not has_opencode_2_daemon and not has_systemd_svc:
            return False, ""

        if not force:
            active_count = count_active_cli_instances(
                self.binary_name,
                daemon_patterns=["serve", "web", "service", "acp"],
            )
            if active_count > 0:
                return (
                    False,
                    f"Detected {active_count} active opencode instance(s); "
                    "kept existing sessions intact. "
                    "New instances will use updated config.",
                )

        if has_opencode_2_daemon and bin_path:
            try:
                res = subprocess.run(
                    [bin_path, "service", "restart"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    env=sanitize_subprocess_env(),
                )
                if res.returncode == 0:
                    return True, "Refreshed opencode 2.0 service daemon."
            except Exception:
                pass

        if has_systemd_svc:
            try:
                res = subprocess.run(
                    ["systemctl", "--user", "restart", systemd_svc_name],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    env=sanitize_subprocess_env(),
                )
                if res.returncode == 0:
                    return True, f"Refreshed {systemd_svc_name}."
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
            raise SwitchError("provider specification required for opencode")

        tmp_root = make_ephemeral_dir("xpx-run-opencode-")
        tmp_cfg = tmp_root / "config"
        tmp_data = tmp_root / "data"
        tmp_state = tmp_root / "state"
        try:
            ensure_private_dir(tmp_cfg)
            ensure_private_dir(tmp_data)
            ensure_private_dir(tmp_state)

            symlink_dir_entries(
                self.config_dir_path,
                tmp_cfg,
                exclude=set(CONFIG_NAMES) | {"models.json"},
            )
            src_cfg = self.find_config_file()
            if src_cfg.is_file():
                with contextlib.suppress(Exception):
                    parsed = json5.loads(src_cfg.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        atomic_write_bytes(
                            tmp_cfg / "opencode.json",
                            (
                                json.dumps(parsed, indent=2, ensure_ascii=False) + "\n"
                            ).encode("utf-8"),
                        )

            exclude_data = {"auth.json", "account.json"}
            if not share_session:
                exclude_data |= {
                    "opencode.db",
                    "opencode.db-shm",
                    "opencode.db-wal",
                    "storage",
                    "snapshot",
                }
            symlink_dir_entries(self.data_dir_path, tmp_data, exclude=exclude_data)

            OpenCodeAdapter(config_dir=tmp_cfg, data_dir=tmp_data).apply(spec)

            env = dict(os.environ)
            env["OPENCODE_CONFIG_DIR"] = str(tmp_cfg)
            env["OPENCODE_DATA_DIR"] = str(tmp_data)
            env["XDG_STATE_HOME"] = str(tmp_state)
            if share_session:
                ensure_private_dir(self.data_dir_path)
                env["OPENCODE_DB"] = str(self.data_dir_path / "opencode.db")
            else:
                env["OPENCODE_DB"] = str(tmp_data / "opencode.db")

            yield EphemeralLaunchSpec(
                binary=self.binary_name,
                cmd_prefix=[self.binary_name],
                env=env,
                temp_dir=tmp_root,
            )
        finally:
            cleanup_ephemeral_dir(tmp_root, keep=keep_tmp)
