# Changelog

Release notes for this project. `xpx upgrade` prints the newest notes before it
replaces the binary, so keep them short and user-facing: one line per new
capability, no implementation detail and no bug-fix entries.

Add your entry under `## [Unreleased]` while a change is in review; the release
workflow moves it to the version being tagged.

## [Unreleased]

## [2.5.6] - 2027-01-02

- Fix `xpx apply agy --account` on Windows so the switched account takes effect (sync the active token into Windows Credential Manager) and `xpx run` no longer hangs or copies the user profile.

## [2.5.5] - 2026-12-31

- Bundle `certifi` CA certificates and configure `SSL_CERT_FILE` automatically at startup when OpenSSL's default trust store is unavailable, fixing `CERTIFICATE_VERIFY_FAILED` errors in standalone macOS binaries during `xpx upgrade` and other HTTPS commands.

## [2.5.4] - 2026-12-31

- Sync Antigravity (`agy`) OAuth accounts with macOS Keychain (`gemini/antigravity-unified` and `gemini/antigravity`) and force file-based token storage for isolated `xpx run` and `xpx account login` sessions so account switching works on macOS.

## [2.5.3] - 2026-12-30

- Publish standalone macOS Intel (`x86_64`) release binaries (`macos-x86_64`) alongside Apple Silicon, Linux, and Windows builds.

## [2.5.2] - 2026-12-16

- Recognize regional model suffixes (such as `-sg`, `-us`, and `-us-east`) during `xpx models sync` so models like `global:deepseek-v4.1-flash-sg` inherit their base model's context window, reasoning levels, and modalities while staying distinguishable in pickers.
- Upgrade `xpx models sync --force` to bypass cached catalog data, prune stale models removed by the provider, and reset all model metadata to catalog defaults.

## [2.5.1] - 2026-12-08

- Restore host library search paths before spawning external agent CLIs from the standalone `xpx` binary so tools like `agy` and their `bash` subshells run cleanly without GLIBC version conflicts.

## [2.5.0] - 2026-12-08

- Add `xpx run` to launch isolated temporary instances of `agy`, `codex`, `pi`, `claude`, and `opencode` with any configured provider or account, forwarding native agent flags and optionally sharing session history via `--share-session`.
- Propagate model vision and input modalities to Pi (`input`) and OpenCode (`modalities` and `attachment`), refresh the shared model catalog during `xpx models sync`, and display input modalities in `xpx models list`.

## [2.4.0] - 2026-11-16

- Keep Codex sessions resumable after switching providers by writing one fixed runtime provider key; existing sessions with historical keys are left untouched.
- Stop a Codex background daemon that cached the previous provider's key, and warn when running sessions must be closed first, so `apply` no longer leaves new sessions failing with 401 invalid API key.

## [2.3.0] - 2026-10-28

- Change any provider field with one `xpx set <provider>` command, including `--key`, `--base-url`, `--default-model`, `--header`, and `--name`; `xpx auth`, `xpx config`, and `xpx rename` have been removed.
- Edit a single client's overrides with `xpx set <provider> <client> --fast`, keeping fast mode, wire API, and headers scoped per provider and per client.
- Inspect providers with `xpx show`, which summarizes all of them, details one, or reveals the key with `--reveal-key`; `xpx auth show` and `xpx config show` have been removed.
- Create or update models with `xpx models set <provider> <model>`; `xpx models add` has been removed.
- Run `xpx test --deep` for end-to-end prompt checks; it replaces `xpx ping`, which has been removed.
- Manage agent CLIs only through `xpx agent install` and `xpx agent update`; the top-level `install` and `update` shortcuts and `apply --reset` have been removed.
- Get an error instead of a false success when passing options a client cannot honor or a provider protocol it does not support.
- Rename a provider without losing its cached model catalog or active-client bindings.
- Pick up reasoning effort, context windows, and modalities for regionally namespaced models such as `cn:glm-5.3` and `global:gpt-5.4` during `xpx models sync`.

## [2.2.10] - 2026-10-28

- Recognize regional and gateway model namespaces (e.g. `cn:`, `global:`, `us-east:`) during `xpx models sync`, so those models pick up reasoning effort, context window, and modality metadata instead of falling back to defaults.
- Refresh stale placeholder catalog entries on `xpx models sync` while preserving any metadata you configured explicitly.
- Keep namespaces, variants, and tags visible in model display names so `cn:glm-5.3` and `global:glm-5.3` stay distinguishable in agent model pickers.
- Support OpenRouter variants (`:free`, `:nitro`), Ollama tags (`llama3:8b`, `@sha256:`), `@version` suffixes, and context annotations (`gpt-5.4[1m]`) without misreading them as namespaces.

## [2.2.9] - 2026-10-19

- Support parallel agent CLI updates for `xpx agent update --all` and comma-separated targets (e.g. `xpx update codex,agy`).
- Capture background process output in agent updates to eliminate terminal output interleaving.
- Support comma-separated target agent CLI installation in `xpx agent install` (e.g. `xpx install codex,agy`).

## [2.2.8] - 2026-10-14

- Refresh background daemons for Codex, OpenCode 2.0, Claude Code, and Antigravity upon `xpx apply`.
- Protect active interactive CLI sessions and instances during daemon refresh unless `--restart-daemon` is explicitly specified.
- Normalize Anthropic protocol `baseURL` in Pi coding agent to prevent duplicate `/v1` endpoint paths.

## [2.2.7] - 2026-09-30

- Support slash-delimited model identifiers and multi-positional arguments in `xpx apply`.
- Clarify provider and model distinction in `xpx apply` feedback and dry-run messages.
- Expand status dashboard active model column width to accommodate longer model identifiers.
- Register `deepseek-v4.1-flash-fast` and its alias in the shared model catalog.
- Support unauthenticated release discovery and rate limit fallback in `xpx upgrade`.

## [2.2.6] - 2026-09-29

- Add `xpx models add` command to register custom models and capability preferences directly into provider catalogs.
- Configure supported reasoning effort ladders via `--effort` in `xpx models add` and `xpx models set`.
- Remove effort pinning during `xpx apply`, delegating runtime thinking switching to agent CLIs via catalog definitions.
- Introduce automated i18n key parity, placeholder, and leak scanner tool.

## [2.2.5] - 2026-09-29

- Normalize model catalog loading, resolution, and fallback into unified control plane domain services across all target adapters.
- Consolidate reasoning effort resolution across Codex, OpenCode, Pi, and Cursor using authoritative shared catalog metadata.
- Automatically enrich provider models with context windows, output limits, and thinking levels during configuration emission.

## [2.2.4] - 2026-09-29

- Support `--effort` argument on `xpx apply` to configure reasoning effort and thinking levels.
- Update Pi coding agent runtime configuration with active provider, model, and thinking levels in `settings.json`.
- Manage Pi credentials in `auth.json` and configure `thinkingLevelMap` in `models.json`.
- Propagate reasoning effort across Codex (`model_reasoning_effort`) and Claude Code (`effortLevel`).
- Display active thinking level for Pi in `xpx status` dashboard.

## [2.2.3] - 2026-09-24

- Automatically generate and emit model catalog in OpenCode configuration (`opencode.json` and `models.json`) upon `xpx apply`.
- Automatically generate and emit `models.json` for Pi coding agent upon `xpx apply`.
- Synchronize provider models into Cursor IDE catalog (`availableDefaultModels2`) and multi-surface model settings upon `xpx apply`.
- Retain previously active models in OpenCode, Pi, and Cursor to prevent model switching and session lookup failures.
- Automatically refresh OpenCode, Pi, Cursor, and Claude model configurations when synchronizing or updating provider models.
- Track active provider source names for Cursor and Claude in `xpx status`.

## [2.2.2] - 2026-09-23

- Automatically generate and emit `models.json` catalog for Codex CLI upon `xpx apply`.
- Configure `model_catalog_json` in `~/.codex/config.toml` to support session resumption and model switching in `/models`.
- Retain previously active models in `models.json` to prevent session resume lookup failures.
- Automatically refresh Codex `models.json` when synchronizing or updating provider models.

## [2.2.1] - 2026-09-22

- Smooth screen transitions with page-level clearing across interactive wizard steps and submenus.
- Fix cursor alignment and indentation jitter when moving through interactive selection items.
- Fix Pi CLI agent package reference to `@earendil-works/pi-coding-agent` with native update support.
- Silent exit when quitting interactive control plane wizard.

## [2.2.0] - 2026-09-22

- Display installed CLI version of each agent in `xpx status` dashboard.
- New `xpx agent` command domain for listing, installing, and updating target agent CLIs.
- Support `xpx agent install [target] [--all]` to automate installation of missing agent CLIs.
- Support `xpx agent update [target] [--all]` to update installed agent CLIs.
- Interactive Agent Management wizard in `xpx` main menu with full i18n support.

## [2.1.0] - 2026-09-21

- Interactive control plane wizard (`xpx` / `xpx interactive`) with live status dashboard and fuzzy search.
- Multi-language localization support with Chinese and English interface options.
- Codex capability isolation restricting `--fast`, `--web-search`, and `--wire-api` strictly to Codex.
- Claude Code adapter auto-normalizes custom proxy base URLs and syncs subagent models.
- Enhanced interactive model listing and multi-target batch application.

## [2.0.0] - 2026-09-20

- Unified single control plane CLI `xpx` managing Codex, OpenCode, Claude, Cursor, Antigravity, and Pi.
- Dedicated `apply` engine isolating client config rendering with multi-tier overrides and memory persistence.
- Centralized model catalog integration, auto-syncing capabilities, contexts, and reasoning tiers.
- Unified account lifecycle management for OAuth and session-based agent accounts.
- Comprehensive `doctor` health inspection, repairing orphan state and dangling configurations.
- Concurrent `ping --all` testing connectivity and real prompt latency across configured targets.
- Automatic one-time migration from legacy configurations to unified `~/.xpx/`.

## [1.5.4] - 2026-09-20

- `upgrade` shows what's new before it installs, and `upgrade --notes`
  prints the newest notes on their own.
- `/model` offers each model's real reasoning levels, including `medium`,
  `xhigh`, `max`, and `ultra` where the model supports them, instead of only
  `low`, `high`, and `max`. Levels for 116 models come from vendor docs.
- Models with only a thinking switch are labelled that way, and models without
  a thinking mode no longer ask you to choose a level.
- `models sync --force` resets a provider's reasoning levels, and
  `models update --set supported_reasoning_levels=...` edits one model.
- New Qwen models in the shared catalog, such as `qwen3.8-max`,
  `qwen3.8-flash`, `qwen3.7-plus`, `qwen3-vl-plus`, and `qwq-plus`.

## [1.5.3] - 2026-09-11

- `upgrade` reports download and install progress.

## [1.5.2] - 2026-09-10

- `export` converts OpenAI-compatible provider settings into other tools'
  import formats.

## [1.5.1] - 2026-09-09

- Model metadata is refreshed from the versioned catalog in this repository,
  filling in display name, context, and output limits for models that
  providers report by ID only.

## [1.5.0] - 2026-09-08

- `models list`, `models sync`, `models set`, and `models update` for Codex,
  OpenCode, and Claude, with per-provider catalog files.
