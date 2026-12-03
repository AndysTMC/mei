# Mei Coding & Architecture Standards

This document is the engineering standard for Mei across both the Python runtime (`runtime/src/mei/`) and the GNOME Shell 50+ extension (`src/`). For the full visual architecture and subsystem flows, see [Comprehensive System Architecture](architecture.md); for the quick overview and verification commands, see [System Map](system-map.md). Accepted architectural decisions live in [docs/decisions/](../decisions/_index.md).

---

## 1. Core Engineering Principles

1. **Real contracts, zero ceremonial abstractions:** Define an `ABC` or `Protocol` (Python) or `interface` (TypeScript) only when a boundary has real polymorphic implementations or injectable seams (`SecretStore`, `ScreenLockTarget`, `LogRedactor`, `PolicyRule`, `ModelProvider`, `OriginGuard`, `Capability`, `EventPublisher`, `Disposable`, `FileViewer`, `PopupDelegate`). Prefer concrete classes over unused single-implementation wrappers.
2. **Cohesive nesting, right-sized modules:** Group related classes into focused subpackages (`channels/voice/{audio,models,text,worker}`, `agent/{runner,context}`, `shell/{presenters,panel,views}`). Avoid both tiny pass-through files and multi-lifecycle god-objects.
3. **Map storage and wire shapes once:** Keep SQL queries strictly inside `memory/store/` and map rows into typed views (`memory/store/views.py`). Keep D-Bus wire DTOs in `runtime/src/mei/protocol.py` and `src/domain/contracts/protocol.ts`, verified for parity by `test_architecture.py`.
4. **Centralized constants:** Operational limits, context budgets, retry bounds, timeouts, and protocol identifiers live in immutable namespace classes (`runtime/src/mei/domain/constants.py` and `src/domain/contracts/constants.ts`).
5. **EGO & runtime safety invariants:**
   - **Pre-stream retries only:** Never retry a model request after tokens or tool calls have been emitted. Rebuild privacy-filtered context freshly before every outbound attempt (initial send, transient backoff retry, and compatibility fallback).
   - **GJS lifecycle symmetry:** Every Shell/GTK4 component owning signals, GLib sources, or `Gio.Cancellable`s implements `Disposable` and cleans up deterministically on `destroy()` / `disable()`.
   - **Zero Shell main-loop blocking:** Never perform synchronous disk I/O, network I/O, or unbounded image/markdown decoding on the GNOME Shell compositor thread.
   - **System-Python worker boundary:** `mei/tools/computer/worker/` runs under `/usr/bin/python3` with stdlib + system PyGObject only (zero third-party dependencies such as `msgspec`).
   - **EGO readability & comment discipline:** Ship unminified production JS (`minify: false` in `esbuild.js`) with concise, high-signal comments—no repetitive boilerplate.
6. **Every commit stays green:** Land small, signed, atomic commits that pass static checks, tests, and automated architecture guards. Never weaken assertions or add `# type: ignore` / `as any` to hide defects.

---

## 2. Python Runtime (`runtime/src/mei/`) — 8-Pillar Architecture

### 2.1 Dependency Direction (Strict One-Way DAG)

```text
channels, lifecycle  ──▶  agent  ──▶  { models, tools, guardrails, memory }  ──▶  ops  ──▶  domain
```

**Automated invariants (`runtime/tests/unit/test_architecture.py`):**
- Zero circular imports between packages.
- `domain/` has **zero** internal `mei.*` imports and **zero** I/O.
- `ops/` imports only `domain/` (and stdlib).
- Peer pillars (`memory/`, `guardrails/`, `models/`, `tools/`) never import upward into `agent/`, `channels/`, `lifecycle/`, or `app.py`.
- All SQL statements live strictly inside `memory/store/`.

### 2.2 Pillar Inventory

| Pillar | Responsibility | Key Contracts & Modules |
|---|---|---|
| **`domain/`** | Zero-I/O leaf: enums, constants, value types, shared ports | `states.py`, `constants.py`, `types.py`, `ports.py` (`SecretStore`, `ScreenLockTarget`, `LogRedactor`, `Runner`, `BridgePort`, `DesktopPort`, `MemoryPort`, `Notifier`, `TextExtractor`) |
| **`ops/`** | Cross-cutting runtime plumbing | `logging.py` (`DefaultLogRedactor`, `scrub`, `redact`, `RECENT`), `runtime.py` (`WriterLock`, `OnDemandResource`, `XdgPaths`, `spawn`, `drain`, `need`) |
| **`memory/`** | Persistence and Secret Service keyring | `store/` (`Store`, `Tx`, `migrations.py`, `repo.py`, `agent.py`, `memory.py`, `views.py`), `secrets/` (`KeyringSecretStore`, DH session) |
| **`guardrails/`** | Deterministic Chain-of-Responsibility policy engine | `base.py` (`PolicyRule`), `engine.py`, `rules/` (`BlocklistRule`, `RiskFloorRule`, `GrantRule`, `PresetRule`), `path_rules.py`, `provenance.py` |
| **`models/`** | LLM wire adapters, transport, catalog, and credential scrubbing | `base.py` (`Provider`, `ModelProvider`, `OriginGuard`), `factory.py` (`ProviderFactory`), `middleware/` (`KeyScrubbingProvider`), `transport/` (`http.py`, `catalog.py`), `providers/` (`anthropic`, `gemini`, `openai_chat`, `ollama`, `fake`, `profiles`) |
| **`tools/`** | Model-facing capabilities, registry, sandbox, OS adapters, computer use | `base.py` (`Capability`, `Env`, `ActionContext`), `registry.py`, `sandbox/` (`Sandbox`, `builder.py`), `builtin/`, `os/`, `computer/` (`Desktop`, `jail.py`, stdlib `/usr/bin/python3` `worker/`) |
| **`agent/`** | Task orchestration, durable execution loop, janitor, context assembly | `base.py` (`EventPublisher`), `engine.py` (`Engine`), `events.py` (`EventBus`), `janitor.py` (`ConversationJanitor`), `runner/` (`TaskLoop`, `ActionExecutor`, `ledger`, `finish`, `recovery`), `context/` (`assembler`, `decide`, `ending`, `memories`, `prompt`, `remember`, `streaming`) |
| **`channels/`** | External I/O surfaces (D-Bus IPC and voice) | `dbus/` (`RuntimeService`, `AuthMiddleware`, `DbusAuthenticator`, `ShellBridgeClient`, `Notices`, `screen.py`, `ports.py`, `handlers/`), `voice/` (`VoiceController`, `VoiceSessionState`, `cloud.py`, `jail.py`, `wire.py`, `audio/`, `models/`, `text/`, `worker/`) |
| **`lifecycle/`** | User-scoped install, setup checks, legacy GSettings/chat import | `install.py`, `setup.py`, `legacy.py` |
| **Root** | IPC protocol shapes, composition root, CLI | `protocol.py`, `app.py`, `__main__.py` |

### 2.3 Python Conventions

- **Frozen domain & wire models:** Prefer `msgspec.Struct(frozen=True, kw_only=True)` for wire/domain records or `@dataclass(frozen=True, slots=True)`.
- **Async & descriptor ownership:** Never pass borrowed `dir_fd`s into `asyncio.to_thread()` inside a `with` block that closes them on cancellation; duplicate or transfer ownership cleanly. Never block the `asyncio` event loop with synchronous file walks, recursive deletes, large reads, or SQLite calls from worker threads.
- **Naming:** Use full domain nouns (`TaskState`, `Execution`, `EventBus`, `OnDemandResource`, `KeyScrubbingProvider`) rather than single-letter or duplicate rename aliases.
- **Static checks:** Must pass `ruff check src tests evals` and `pyright` with zero errors and zero unnecessary `# type: ignore`.

---

## 3. GNOME Shell Extension (`src/`) — 4-Layer Architecture

### 3.1 Dependency Direction (Strict One-Way DAG)

```text
  shell  ──┐
           ├──▶  client  ──▶  domain
  prefs  ──┘
```

**Automated invariants (`tests/architecture.test.ts` and `scripts/check-bundle.js`):**
- Zero loose `.ts` files at `src/` root; entrypoints live inside their owning layers (`src/shell/extension.ts`, `src/shell/dropWindow.ts`, `src/prefs/prefs.ts`).
- `domain/` is **100% pure TypeScript**: zero `gi://` or `resource://` imports.
- `client/` holds shared `Gio`/`GLib`/`Secret` adapters: zero `gi://St`, `Clutter`, `Meta`, `Shell`, `Gtk`, or `Adw` imports.
- `shell/` and `prefs/` never import each other.
- Production bundles (`dist/`) remain strictly UI-only: zero HTTP clients (`gi://Soup`), zero file writes, zero provider URLs, zero dev hooks (`__DEV__`), and zero synchronous Shell main-loop I/O.

### 3.2 Layer Inventory

| Layer | Responsibility | Key Modules |
|---|---|---|
| **`src/domain/`** | Pure contracts, constants, markdown parser, and state models | `contracts/` (`protocol.ts` discriminated `Envelope` union, `constants.ts`, `interfaces.ts`: `Disposable`, `FileViewer`, `PopupDelegate`, `ConnectionStatus`, `TransportCallOptions`); `state/` (`projection.ts`, `timeline.ts`, `voice.ts`, `voiceBarModel.ts`, `attachment.ts`, `providers.ts`, `providerCatalog.ts`, `notices.ts`, `redaction.ts`, `setupText.ts`, `pageSize.ts`, `viewerKind.ts`); `markdown/` |
| **`src/client/`** | Shared D-Bus, keyring, and GLib lifecycle plumbing | `dbus/` (`client.ts`, `settings.ts`), `keyring/` (`keyring.ts`), `glib/` (`logger.ts`, `sources.ts`) |
| **`src/shell/`** | GNOME Shell process: composition root, presenters, panel actors, and St views | `extension.ts`, `dropWindow.ts`, `bridge.ts`; `presenters/` (`controller.ts`, `draftPresenter.ts`, `voicePresenter.ts`, `workPresenter.ts`, dev-only `devHooks.ts`); `panel/` (`indicator.ts`, `dropZone.ts`, `computerChip.ts`); `views/` (`popup/`, `chat/`, `markdown/`, `viewers/`, `theme.ts`, `effects.ts`) |
| **`src/prefs/`** | GTK4/Adwaita Preferences window & setup assistant | `prefs.ts`, `base.ts`, `setupAssistant.ts`, `pages/` (4 HIG tabs: General, Assistant, Safety, Logs), `subpages/`, `widgets.ts` |

### 3.3 TypeScript & GJS Conventions

- **Inverted view delegates:** Views render state and emit typed callbacks through `PopupDelegate` (`ChatPopup.bindDelegate(...)`); presenters own RPC orchestration and state transitions.
- **Deterministic disposal (`Disposable`):** Track GLib timers/idles via `SourceRegistry` and guard async RPC continuations against `_destroyed` and stale navigation generations so `disable()` or closing Settings never touches a disposed actor.
- **Strict typing:** Zero `any` and zero unsafe casts on D-Bus event payloads (narrow on `Envelope['type']`).
- **Styling:** Keep theme colors in `.mei-dark` / `.mei-light` rules inside `stylesheet.css` rather than scattered inline hex overrides.

---

## 4. Documentation Standard

1. **Module headers (enforced by automated tests):**
   - Every Python module under `runtime/src/mei/` starts with a concise module docstring stating its responsibility and key invariants.
   - Every TypeScript module under `src/` starts with a JSDoc module header containing `SPDX-License-Identifier: GPL-3.0-only`.
2. **Contracts & classes:** Document purpose, ownership/lifecycle invariants, and non-obvious error modes; skip trivial boilerplate on one-line getters or obvious private helpers.
3. **Compatibility tags:** Mark deliberate user-facing compatibility code (such as v1 GSettings/chat import or retired provider IDs) with `COMPAT:` explaining why it remains.
4. **Living docs kept in lockstep:** Update [Comprehensive System Architecture](architecture.md), [System Map](system-map.md), [Request Lifecycle](request-lifecycle.md), [Security Model](security-model.md), [IPC Protocol Reference](../reference/ipc-protocol.md), [Database Schema Reference](../reference/database-schema.md), [README.md](../../README.md), and [CONTRIBUTING.md](../../CONTRIBUTING.md) whenever boundaries, RPCs, events, or tables change. Automated tests in `test_architecture.py` enforce link validity, method/auth-tier/sync-async parity, event parity, and schema version parity.
