from __future__ import annotations

import io
import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from lib.common.errors import SwitchError
from lib.xpx.models.catalog import (
    add_model_to_catalog,
    enrich_model_metadata,
    get_consolidated_provider_models,
    resolve_model_effort,
    update_model_preference,
)
from lib.xpx.models.sync import fetch_remote_models, sync_provider_models
from lib.xpx.store.catalog_store import CatalogStore
from lib.xpx.store.provider_store import ProviderSpec, ProviderStore


class MockResponse:
    def __init__(self, data: dict[str, Any] | list[Any]) -> None:
        self.payload = json.dumps(data).encode("utf-8")
        self.fp = io.BytesIO(self.payload)

    def read(self, limit: int = -1) -> bytes:
        return self.fp.read(limit)

    def __enter__(self) -> MockResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        pass


@pytest.fixture
def xpx_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".xpx"
    monkeypatch.setenv("XPX_HOME", str(home))
    return home


def test_enrich_model_metadata() -> None:
    # Model in shared catalog
    meta = enrich_model_metadata("deepseek-reasoner")
    assert meta.id == "deepseek-reasoner"
    lower_name = meta.display_name.lower()
    assert "deepseek" in lower_name or "reasoner" in lower_name
    assert meta.context_window > 0

    # Custom unknown model
    custom = enrich_model_metadata("my-custom-model")
    assert custom.id == "my-custom-model"
    assert custom.display_name == "my-custom-model"
    assert custom.context_window == 128000
    assert custom.max_output_tokens == 8192


def test_fetch_remote_models(monkeypatch: pytest.MonkeyPatch) -> None:
    def mock_urlopen(req: urllib.request.Request, timeout: int = 15) -> MockResponse:
        assert req.get_header("Authorization") == "Bearer sk-test"
        return MockResponse({"data": [{"id": "model-b"}, {"id": "model-a"}]})

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    models = fetch_remote_models("https://api.example.com/v1", "sk-test")
    assert models == ["model-a", "model-b"]


def test_sync_provider_models(xpx_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pv_store = ProviderStore()
    pv_store.save(
        ProviderSpec(
            name="testpv",
            base_url="https://api.test.com/v1",
            api_key="sk-test",
        )
    )

    def mock_urlopen(req: urllib.request.Request, timeout: int = 15) -> MockResponse:
        return MockResponse(
            {
                "data": [
                    {"id": "deepseek-reasoner"},
                    {"id": "unknown-model"},
                ]
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    catalog = sync_provider_models("testpv")
    assert catalog.provider == "testpv"
    assert "deepseek-reasoner" in catalog.models
    assert "unknown-model" in catalog.models

    loaded = CatalogStore().get("testpv")
    assert loaded is not None
    assert "deepseek-reasoner" in loaded.models

    # Default model was auto-assigned because none was set
    pv = pv_store.require("testpv")
    assert pv.default_model in {"deepseek-reasoner", "unknown-model"}


def test_sync_provider_models_force_refreshes_and_prunes(
    xpx_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.common import model_catalog as common_catalog
    from lib.xpx.models.catalog import clear_shared_catalog_cache
    from lib.xpx.store.catalog_store import ModelMetadata

    common_catalog._MEMORY_CACHE.clear()
    common_catalog._REMOTE_CACHE.clear()
    clear_shared_catalog_cache()

    pv_store = ProviderStore()
    pv_store.save(
        ProviderSpec(
            name="forcepv",
            base_url="https://api.force.com/v1",
            api_key="sk-test",
            default_model="global:deepseek-v4.1-flash-sg",
        )
    )

    cat_store = CatalogStore()
    from lib.xpx.store.catalog_store import ProviderCatalog

    cat_store.save(
        ProviderCatalog(
            provider="forcepv",
            updated_at="2026-01-01T00:00:00Z",
            models={
                "stale-removed-model": ModelMetadata(
                    id="stale-removed-model",
                    display_name="Stale Model",
                    context_window=64000,
                ),
                "global:deepseek-v4.1-flash-sg": ModelMetadata(
                    id="global:deepseek-v4.1-flash-sg",
                    display_name="Old Custom Name",
                    context_window=64000,
                    max_output_tokens=4096,
                    supported_reasoning_levels=["low"],
                    default_reasoning_level="low",
                ),
            },
        )
    )

    # Pre-populate in-memory shared catalog cache with an older entry to verify
    # force=True bypasses it and re-fetches from remote.
    stale_shared = common_catalog.CatalogResult(
        entries={
            "deepseek-v4.1-flash": {
                "display_name": "Stale Shared Flash",
                "context_window": 128000,
                "max_output_tokens": 8192,
                "input_modalities": ["text"],
                "reasoning_levels": [{"effort": "low"}],
                "reasoning_default": "low",
            }
        },
        aliases={},
        version="2099-01-01",
        source="remote",
    )
    shared_url = common_catalog._catalog_url()
    common_catalog._REMOTE_CACHE[shared_url] = stale_shared

    def mock_urlopen(req: urllib.request.Request, timeout: int = 15) -> MockResponse:
        url = req.full_url
        if url.endswith("/models"):
            return MockResponse({"data": [{"id": "global:deepseek-v4.1-flash-sg"}]})
        return MockResponse(
            {
                "schema_version": 1,
                "catalog_version": "2099-12-31",
                "models": {
                    "deepseek-v4.1-flash": {
                        "display_name": "DeepSeek V4.1 Flash",
                        "context_window": 1048576,
                        "max_output_tokens": 943718,
                        "input_modalities": ["text", "image"],
                        "reasoning_levels": ["low", "high", "max"],
                        "reasoning_default": "high",
                    }
                },
                "aliases": {},
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    synced = sync_provider_models("forcepv", force=True)
    assert list(synced.models.keys()) == ["global:deepseek-v4.1-flash-sg"]
    assert "stale-removed-model" not in synced.models

    meta = synced.models["global:deepseek-v4.1-flash-sg"]
    assert meta.display_name == "DeepSeek V4.1 Flash [global] [sg]"
    assert meta.context_window == 1048576
    assert meta.max_output_tokens == 943718
    assert meta.input_modalities == ["text", "image"]
    assert meta.supported_reasoning_levels == ["low", "high", "max"]
    assert meta.default_reasoning_level == "high"
    # Existing provider default_model must remain intact
    assert pv_store.require("forcepv").default_model == "global:deepseek-v4.1-flash-sg"


def test_update_model_preference(xpx_env: Path) -> None:
    pv_store = ProviderStore()
    pv_store.save(
        ProviderSpec(
            name="myprovider",
            base_url="https://api.my.com/v1",
            api_key="sk-test",
        )
    )

    meta = update_model_preference(
        "myprovider",
        "deepseek-reasoner",
        is_default=True,
        context=64000,
        max_output=4096,
    )
    assert meta.context_window == 64000
    assert meta.max_output_tokens == 4096

    pv = pv_store.require("myprovider")
    assert pv.default_model == "deepseek-reasoner"

    with pytest.raises(SwitchError):
        update_model_preference("myprovider", "deepseek-reasoner", context=-1)


def test_refresh_active_adapters_opencode(
    xpx_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pv_store = ProviderStore()
    pv_store.save(
        ProviderSpec(
            name="openpv",
            base_url="https://api.open.com/v1",
            api_key="sk-test",
        )
    )

    opencode_cfg = tmp_path / "opencode_conf"
    opencode_cfg.mkdir(parents=True)
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(opencode_cfg))

    (opencode_cfg / "opencode.json").write_text(
        json.dumps(
            {
                "provider": {
                    "openpv": {
                        "options": {"baseURL": "https://api.open.com/v1"},
                    }
                },
                "model": "openpv/initial-model",
            }
        ),
        encoding="utf-8",
    )

    def mock_urlopen(req: urllib.request.Request, timeout: int = 15) -> MockResponse:
        return MockResponse({"data": [{"id": "synced-model-1"}]})

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

    sync_provider_models("openpv")

    # Verify that opencode config was refreshed with synced-model-1
    cfg_data = json.loads((opencode_cfg / "opencode.json").read_text(encoding="utf-8"))
    models = cfg_data["provider"]["openpv"]["models"]
    assert "synced-model-1" in models
    assert (opencode_cfg / "models.json").is_file()

    # Update model preference and verify opencode reflects it
    update_model_preference("openpv", "synced-model-1", context=32000)
    refreshed_data = json.loads(
        (opencode_cfg / "opencode.json").read_text(encoding="utf-8")
    )
    assert (
        refreshed_data["provider"]["openpv"]["models"]["synced-model-1"]["limit"][
            "context"
        ]
        == 32000
    )


def test_resolve_model_effort(xpx_env: Path) -> None:
    # 1. Explicit effort overrides everything
    assert resolve_model_effort("pv", "any-model", explicit_effort="low") == "low"
    assert resolve_model_effort("pv", "any-model", explicit_effort="  max  ") == "max"

    # 2. None model
    assert resolve_model_effort("pv", None) is None

    # 3. Model from shared catalog with reasoning default
    effort = resolve_model_effort("pv", "deepseek-reasoner")
    assert effort in {"high", "default", "medium", "low"}

    # 4. Model with provider prefix stripped
    effort_prefixed = resolve_model_effort("my-pv", "my-pv/deepseek-reasoner")
    assert effort_prefixed == effort

    # 5. Model with provider-specific custom catalog override
    pv_store = ProviderStore()
    pv_store.save(
        ProviderSpec(
            name="my-pv",
            base_url="https://api.test.com/v1",
            api_key="sk-test",
        )
    )
    update_model_preference(
        "my-pv",
        "custom-model",
        effort="medium",
    )
    # Give it reasoning levels
    cat_store = CatalogStore()
    cat = cat_store.get("my-pv")
    assert cat is not None
    cat.models["custom-model"].supported_reasoning_levels = ["low", "medium", "high"]
    cat.models["custom-model"].default_reasoning_level = "medium"
    cat_store.save(cat)

    assert resolve_model_effort("my-pv", "custom-model") == "medium"


def test_get_consolidated_provider_models(xpx_env: Path) -> None:
    pv_store = ProviderStore()
    pv_store.save(
        ProviderSpec(
            name="consolidated-pv",
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            default_model="consolidated-pv/deepseek-chat",
        )
    )

    models = get_consolidated_provider_models(
        provider_name="consolidated-pv",
        applied_model="consolidated-pv/deepseek-reasoner",
        previous_model="previous-model",
        extra_models=["extra-model-1"],
    )

    # All models stripped of provider prefix
    assert "deepseek-reasoner" in models
    assert "deepseek-chat" in models
    assert "previous-model" in models
    assert "extra-model-1" in models

    # Metadata enrichment occurred
    assert models["deepseek-reasoner"].supported_reasoning_levels
    assert models["deepseek-chat"].context_window > 0
    assert models["extra-model-1"].context_window == 128000


def test_add_model_to_catalog(xpx_env: Path) -> None:
    pv_store = ProviderStore()
    pv_store.save(
        ProviderSpec(
            name="test-provider",
            base_url="https://api.test.com/v1",
            api_key="sk-test",
        )
    )

    # 1. Add model with auto enrichment
    meta, is_created = add_model_to_catalog("test-provider", "deepseek-reasoner")
    assert is_created is True
    assert meta.id == "deepseek-reasoner"
    lower_name = meta.display_name.lower()
    assert "deepseek" in lower_name or "reasoner" in lower_name
    assert meta.context_window > 0
    assert "high" in meta.supported_reasoning_levels

    # 2. Add custom model with all explicit options
    c_meta, c_created = add_model_to_catalog(
        "test-provider",
        "custom-special",
        display_name="Custom Special Model",
        context=200000,
        max_output=16384,
        effort="high",
        modalities=["text", "image"],
        is_default=True,
    )
    assert c_created is True
    assert c_meta.display_name == "Custom Special Model"
    assert c_meta.context_window == 200000
    assert c_meta.max_output_tokens == 16384
    assert c_meta.supported_reasoning_levels == ["high"]
    assert c_meta.default_reasoning_level == "high"
    assert c_meta.input_modalities == ["text", "image"]

    # Verify multi-level comma-separated effort
    m_meta, _ = add_model_to_catalog(
        "test-provider",
        "custom-multi",
        effort="low, medium, high",
    )
    assert m_meta.supported_reasoning_levels == ["low", "medium", "high"]
    assert m_meta.default_reasoning_level == "high"

    # Verify disabled effort
    d_meta, _ = add_model_to_catalog(
        "test-provider",
        "custom-disabled",
        effort="none",
    )
    assert d_meta.supported_reasoning_levels == ["none"]
    assert d_meta.default_reasoning_level is None

    # Verify provider default_model updated
    pv = pv_store.require("test-provider")
    assert pv.default_model == "custom-special"

    # 3. Update existing model without overwrite
    u_meta, u_created = add_model_to_catalog(
        "test-provider",
        "custom-special",
        context=250000,
    )
    assert u_created is False
    assert u_meta.context_window == 250000
    # display name and modalities preserved
    assert u_meta.display_name == "Custom Special Model"
    assert u_meta.input_modalities == ["text", "image"]

    # 4. Overwrite existing model
    o_meta, o_created = add_model_to_catalog(
        "test-provider",
        "custom-special",
        overwrite=True,
    )
    assert o_created is False
    # Defaults restored from enrichment
    assert o_meta.context_window == 128000

    # 5. Prefix strip
    p_meta, _ = add_model_to_catalog(
        "test-provider",
        "test-provider/prefixed-model",
    )
    assert p_meta.id == "prefixed-model"

    # 6. Errors
    with pytest.raises(SwitchError, match="unknown provider"):
        add_model_to_catalog("non-existent", "m1")

    with pytest.raises(SwitchError, match="cannot be empty"):
        add_model_to_catalog("test-provider", "   ")

    with pytest.raises(SwitchError, match="positive integer"):
        add_model_to_catalog("test-provider", "m1", context=-5)


def test_enrich_model_metadata_namespaced_ids() -> None:
    # Region/gateway namespaced IDs must resolve to the underlying catalog entry
    meta = enrich_model_metadata("cn:deepseek-v4-flash")
    plain = enrich_model_metadata("deepseek-v4-flash")
    assert meta.id == "cn:deepseek-v4-flash"
    assert meta.context_window == plain.context_window
    assert meta.max_output_tokens == plain.max_output_tokens
    assert meta.supported_reasoning_levels == plain.supported_reasoning_levels
    assert meta.default_reasoning_level == plain.default_reasoning_level
    # Namespace stays visible so cn:/global: variants are distinguishable
    assert meta.display_name.endswith("[cn]")
    assert "deepseek" in meta.display_name.lower()

    global_meta = enrich_model_metadata("global:deepseek-v4-flash")
    assert global_meta.display_name.endswith("[global]")
    assert global_meta.display_name != meta.display_name

    # Vendor-prefixed path under a namespace
    vendor = enrich_model_metadata("global:z-ai/glm-5.3")
    assert vendor.context_window > 128000
    assert vendor.supported_reasoning_levels

    # Unknown namespaced models still get sane defaults and keep their identity
    unknown = enrich_model_metadata("cn:no-such-model")
    assert unknown.display_name == "cn:no-such-model"
    assert unknown.context_window == 128000


def test_enrich_model_metadata_region_suffix() -> None:
    plain = enrich_model_metadata("deepseek-v4.1-flash")
    sg_meta = enrich_model_metadata("global:deepseek-v4.1-flash-sg")
    us_meta = enrich_model_metadata("global:deepseek-v4.1-flash-us")

    assert sg_meta.id == "global:deepseek-v4.1-flash-sg"
    assert sg_meta.context_window == plain.context_window
    assert sg_meta.max_output_tokens == plain.max_output_tokens
    assert sg_meta.supported_reasoning_levels == plain.supported_reasoning_levels
    assert sg_meta.default_reasoning_level == plain.default_reasoning_level
    assert sg_meta.input_modalities == plain.input_modalities
    assert sg_meta.display_name == f"{plain.display_name} [global] [sg]"
    assert us_meta.display_name == f"{plain.display_name} [global] [us]"
    assert sg_meta.display_name != us_meta.display_name

    # Non-region suffix must not match base model
    non_region = enrich_model_metadata("deepseek-v4.1-flash-lite")
    assert non_region.display_name == "deepseek-v4.1-flash-lite"
    assert non_region.context_window == 128000

    unknown_region = enrich_model_metadata("plain-model-sg")
    assert unknown_region.display_name == "plain-model-sg"
    assert unknown_region.context_window == 128000


def test_enrich_overrides_placeholder_metadata() -> None:
    from lib.xpx.store.catalog_store import ModelMetadata

    placeholder = ModelMetadata(
        id="cn:deepseek-v4-flash", display_name="cn:deepseek-v4-flash"
    )
    refreshed = enrich_model_metadata(
        "cn:deepseek-v4-flash", existing=placeholder, force_reset=False
    )
    assert refreshed.context_window > 128000
    assert refreshed.supported_reasoning_levels

    # Real, user-authored metadata must be preserved
    curated = ModelMetadata(
        id="cn:deepseek-v4-flash",
        display_name="My Curated Name",
        context_window=64000,
        max_output_tokens=4096,
        supported_reasoning_levels=["low"],
        default_reasoning_level="low",
    )
    kept = enrich_model_metadata(
        "cn:deepseek-v4-flash", existing=curated, force_reset=False
    )
    assert kept.display_name == "My Curated Name"
    assert kept.context_window == 64000
    assert kept.supported_reasoning_levels == ["low"]


def test_candidate_model_ids_shapes() -> None:
    """Every real-world model ID shape must expand correctly.

    Colon semantics differ per provider, so this table is the contract:
    namespaces are prefixes, OpenRouter variants / Ollama tags / digests
    / context annotations are suffixes that must never be mistaken for one.
    """
    from lib.xpx.models.catalog import candidate_model_ids, load_shared_catalog_data

    data = load_shared_catalog_data()
    known = set(data["models"]) | set(data["aliases"])

    # (id, expected candidates) - speculative bases that are absent from the
    # catalog are filtered out, which is what makes this safe.
    cases = {
        "cn:deepseek-v4-flash": ["cn:deepseek-v4-flash", "deepseek-v4-flash"],
        "global:deepseek-v4.1-flash-sg": [
            "global:deepseek-v4.1-flash-sg",
            "deepseek-v4.1-flash",
        ],
        "deepseek-v4.1-flash-us-east": [
            "deepseek-v4.1-flash-us-east",
            "deepseek-v4.1-flash",
        ],
        "deepseek/deepseek-v4.1-flash-sg": [
            "deepseek/deepseek-v4.1-flash-sg",
            "deepseek/deepseek-v4.1-flash",
        ],
        "global:deepseek-v4.1-flash-sg:nitro": [
            "global:deepseek-v4.1-flash-sg:nitro",
            "deepseek-v4.1-flash",
        ],
        "deepseek-v4.1-flash-lite": ["deepseek-v4.1-flash-lite"],
        "plain-model-sg": ["plain-model-sg"],
        "global:z-ai/glm-5.3": ["global:z-ai/glm-5.3", "z-ai/glm-5.3"],
        "us-east:gpt-5.5": ["us-east:gpt-5.5", "gpt-5.5"],
        # catalog variant: keeps identity, base offered as fallback
        "deepseek-chat:free": ["deepseek-chat:free", "deepseek-chat"],
        "gpt-4o:extended": ["gpt-4o:extended"],
        # routing variant: base metadata applies
        "openai/gpt-5.2:nitro": ["openai/gpt-5.2:nitro"],
        # Ollama tags must never be stripped to the left of the colon
        "llama3:8b": ["llama3:8b"],
        "llama3:latest": ["llama3:latest"],
        "orca-mini:3b-q8_0": ["orca-mini:3b-q8_0"],
        "qwen2.5:7b-instruct": ["qwen2.5:7b-instruct"],
        # digest / version suffixes
        "llama3:8b@sha256:abc123": ["llama3:8b@sha256:abc123"],
        "claude-opus-5@default": ["claude-opus-5@default", "claude-opus-5"],
        "claude-opus-5@20250929": ["claude-opus-5@20250929", "claude-opus-5"],
        # context annotations strip to the base model
        "deepseek-v4-flash[1m]": ["deepseek-v4-flash[1m]", "deepseek-v4-flash"],
        # opaque / never guess
        "arn:aws:bedrock:us-east-1::foundation-model/x": [
            "arn:aws:bedrock:us-east-1::foundation-model/x"
        ],
        "acme:internal-model": ["acme:internal-model"],
        "gpt-image-2-4k-\u8d85\u5206": ["gpt-image-2-4k-\u8d85\u5206"],
        "plain-model": ["plain-model"],
    }

    for model_id, expected in cases.items():
        got = candidate_model_ids(model_id, known_ids=known)
        assert got == expected, f"{model_id}: {got} != {expected}"


def test_context_annotation_raises_context_window() -> None:
    # `[1m]` is a context-window override the client strips before requesting
    annotated = enrich_model_metadata("deepseek-v4-flash[1m]")
    plain = enrich_model_metadata("deepseek-v4-flash")
    assert annotated.context_window >= 1_000_000
    assert annotated.max_output_tokens == plain.max_output_tokens
    assert annotated.supported_reasoning_levels == plain.supported_reasoning_levels

    # An annotation may also scale an unknown model up from the 128k default
    scaled = enrich_model_metadata("vendor/unknown-model[200k]")
    assert scaled.context_window == 200_000


def test_catalog_variant_display_name_is_distinct() -> None:
    free = enrich_model_metadata("deepseek-chat:free")
    paid = enrich_model_metadata("deepseek-chat")
    assert free.id == "deepseek-chat:free"
    assert free.display_name.endswith("[free]")
    assert free.display_name != paid.display_name
    # :free is a catalog variant, so it inherits the base metadata but keeps
    # its own identity instead of collapsing into the paid entry.
    assert free.context_window == paid.context_window


def test_refresh_shared_catalog_prefers_newer_cache_and_falls_back(
    xpx_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.common import model_catalog as common_catalog
    from lib.xpx.models.catalog import (
        clear_shared_catalog_cache,
        get_shared_catalog_cache_path,
        load_shared_catalog_data,
        refresh_shared_catalog,
    )

    common_catalog._MEMORY_CACHE.clear()
    common_catalog._REMOTE_CACHE.clear()
    clear_shared_catalog_cache()

    remote_payload = {
        "schema_version": 1,
        "catalog_version": "2099-01-01",
        "models": {
            "deepseek-v4.1-flash": {
                "display_name": "DeepSeek V4.1 Flash",
                "context_window": 1048576,
                "max_output_tokens": 943718,
                "input_modalities": ["text", "image"],
                "reasoning_levels": ["low", "high", "max"],
                "reasoning_default": "high",
            },
            "future-vision-model": {
                "display_name": "Future Vision Model",
                "context_window": 262144,
                "max_output_tokens": 32768,
                "input_modalities": ["text", "image"],
                "reasoning_levels": ["low", "high"],
                "reasoning_default": "high",
            },
        },
        "aliases": {},
    }

    def mock_catalog_urlopen(
        req: urllib.request.Request, timeout: int = 10
    ) -> MockResponse:
        return MockResponse(remote_payload)

    monkeypatch.setattr(urllib.request, "urlopen", mock_catalog_urlopen)

    assert refresh_shared_catalog() is True
    assert get_shared_catalog_cache_path().is_file()

    loaded = load_shared_catalog_data()
    assert loaded.get("catalog_version") == "2099-01-01"
    assert "future-vision-model" in loaded["models"]
    meta = enrich_model_metadata("future-vision-model")
    assert meta.input_modalities == ["text", "image"]

    # Older cached version must not override newer builtin catalog
    common_catalog._MEMORY_CACHE.clear()
    common_catalog._REMOTE_CACHE.clear()
    clear_shared_catalog_cache()
    stale_cache = dict(remote_payload)
    stale_cache["catalog_version"] = "2000-01-01"
    get_shared_catalog_cache_path().write_text(
        json.dumps(stale_cache), encoding="utf-8"
    )
    loaded_fallback = load_shared_catalog_data()
    assert "future-vision-model" not in loaded_fallback["models"]

    # Offline error during refresh_shared_catalog must not raise;
    # falls back to existing cache if present, or False when no cache exists.
    def failing_urlopen(req: urllib.request.Request, timeout: int = 10) -> MockResponse:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)
    common_catalog._MEMORY_CACHE.clear()
    common_catalog._REMOTE_CACHE.clear()
    assert refresh_shared_catalog() is True

    get_shared_catalog_cache_path().unlink()
    common_catalog._MEMORY_CACHE.clear()
    common_catalog._REMOTE_CACHE.clear()
    assert refresh_shared_catalog() is False


def test_enrich_upgrades_stale_text_only_modality(xpx_env: Path) -> None:
    from lib.xpx.store.catalog_store import ModelMetadata

    stale = ModelMetadata(
        id="deepseek-v4.1-flash",
        display_name="DeepSeek: DeepSeek V4.1 Flash",
        context_window=1048576,
        max_output_tokens=943718,
        supported_reasoning_levels=["low", "high", "max"],
        default_reasoning_level="high",
        input_modalities=["text"],
    )
    upgraded = enrich_model_metadata("deepseek-v4.1-flash", existing=stale)
    assert upgraded.input_modalities == ["text", "image"]


def test_update_model_catalog_merges_vision_modalities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    script_path = (
        Path(__file__).resolve().parents[1] / "scripts" / "update_model_catalog.py"
    )
    spec = importlib.util.spec_from_file_location("update_model_catalog", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    today_ts = int(
        __import__("datetime").datetime.now(__import__("datetime").UTC).timestamp()
    )
    catalog_file = tmp_path / "model-catalog.json"
    catalog_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "catalog_version": "2026-01-01",
                "models": {
                    "deepseek-v4.1-flash": {
                        "display_name": "DeepSeek V4.1 Flash",
                        "context_window": 1048576,
                        "max_output_tokens": 943718,
                        "input_modalities": ["text"],
                        "vendor": "deepseek",
                        "reasoning_levels": ["low", "high", "max"],
                        "reasoning_default": "high",
                        "release_date": "2026-10-01",
                    }
                },
                "aliases": {},
                "sources": {},
            }
        ),
        encoding="utf-8",
    )

    openrouter_payload = {
        "data": [
            {
                "id": "deepseek/deepseek-v4.1-flash",
                "name": "DeepSeek V4.1 Flash",
                "created": today_ts,
                "context_length": 1048576,
                "top_provider": {"max_completion_tokens": 943718},
                "architecture": {"input_modalities": ["text", "image", "file"]},
            },
            {
                "id": "openai/gpt-new-vision",
                "name": "GPT New Vision",
                "created": today_ts,
                "context_length": 200000,
                "top_provider": {"max_completion_tokens": 32768},
                "architecture": {"input_modalities": ["text"]},
            },
        ]
    }
    litellm_payload = {
        "openai/gpt-new-vision": {
            "max_input_tokens": 200000,
            "max_output_tokens": 32768,
            "supports_vision": True,
        }
    }

    def fake_fetch(url: str, timeout: int = 15) -> Any:
        if "openrouter" in url:
            return openrouter_payload
        return litellm_payload

    monkeypatch.setattr(mod, "fetch_json", fake_fetch)

    result = mod.update_catalog(cutoff_days=3650, catalog_path=catalog_file)
    models = result["models"]
    assert models["deepseek-v4.1-flash"]["input_modalities"] == ["text", "image"]
    assert models["gpt-new-vision"]["input_modalities"] == ["text", "image"]
