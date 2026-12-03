# Mei System Map

Current shipped architecture across the GNOME Shell 50 extension (`src/`) and the Python systemd user runtime (`runtime/src/mei/`), communicating over Session D-Bus (`com.andystmc.Mei1`, protocol `2.5`).

## Process & Trust Boundaries

```
┌────────────────── GNOME Shell (GJS / TypeScript, UI-only) ──────────────────┐
│  4-layer DAG: { shell, prefs } -> client -> domain (zero loose src/ files)  │
│  src/domain/  100% pure TS contracts, constants, state reducers, markdown   │
│  src/client/  Shared Gio/GLib/Secret adapters (D-Bus, settings, keyring)    │
│  src/shell/   GNOME Shell process (extension.ts, dropWindow.ts, bridge.ts,  │
│               presenters/{controller,draftPresenter,voicePresenter,         │
│               workPresenter}, panel/*, views/{popup,chat,markdown,viewers}) │
│  src/prefs/   Separate GTK4/Adw process (prefs.ts, 4 tabs, lazy subpages)   │
│  * devHooks.ts is stripped from production dist/ bundles (__DEV__ = false). │
└─────────────────────────▲─────────────────────────────┬─────────────────────┘
        D-Bus signals     │  com.andystmc.Mei1          │ D-Bus methods
                          │  (/com/andystmc/Mei1)       ▼
┌────────────────── mei-runtime (Python 3.12+, asyncio) ──────────────────────┐
│  mei/domain/      Zero-dependency leaf (states, types, errors, constants)   │
│  mei/ops/         Logging/redaction, XDG paths, WriterLock, OnDemand        │
│  mei/memory/      Sole SQLite WAL owner (store/) & encrypted keyring        │
│  mei/guardrails/  Chain-of-Responsibility policy rules, provenance, paths   │
│  mei/models/      LLM adapters, HTTP transport, catalog, KeyScrubbing       │
│  mei/tools/       Built-in tools, OS adapters, bubblewrap, computer worker  │
│  mei/agent/       Engine, Janitor, EventBus, TaskLoop + ActionExecutor      │
│  mei/channels/    D-Bus + AuthMiddleware, screen lock, nested voice/{audio, │
│                   models,text,worker}                                       │
│  mei/lifecycle/   Installer, setup status/apply, legacy GSettings import    │
│  mei/app.py       Composition root with try/finally lifecycle drain         │
└─────────────────────────────────────────────────────────────────────────────┘
```

## Deeper Guides

- [Comprehensive System Architecture](architecture.md) — exhaustive system reference with Mermaid diagrams covering topology, layered DAGs, class contracts, IPC protocols, state machines, security/sandboxing, SQLite ER schema, voice, computer use, and packaging.
- [Coding & Architecture Standards](coding-standards.md) — OOP/interface conventions, 8-pillar runtime and 4-layer extension layout, and documentation standards.
- [Request Lifecycle](request-lifecycle.md) — end-to-end flow from keypress/voice to D-Bus, SQLite, policy, execution, and UI projection.
- [Security Model](security-model.md) — caller auth tiers, prompt-injection taint/provenance, `dir_fd` TOCTOU guards, bubblewrap jails, keyring isolation, and kill switches.
- [IPC Protocol Reference](../reference/ipc-protocol.md) — all 45 D-Bus Runtime methods (with auth tiers and sync/async modes), 30 events, reverse `ShellBridge`, and `ControlRevoked`.
- [Database Schema Reference](../reference/database-schema.md) — all 17 SQLite tables, 3 FTS5 indexes, and 11 forward-only migrations.
- [Contributing Guide](../../CONTRIBUTING.md) — local setup, test suites, architecture invariants, and conventions.

## Automated Invariants

- **Acyclic module graphs:** Enforced in both [test_architecture.py](../../runtime/tests/unit/test_architecture.py) (zero Python package cycles, zero-dependency `mei.domain` leaf, strict 8-pillar upward-import bans, zero raw SQL outside `mei.memory.store`, zero `__init__.py` submodule shadowing, nested `channels/voice/` layout, centralized D-Bus handler auth, mandatory module docstrings, and zero stale pre-v2 path references) and [architecture.test.ts](../../tests/architecture.test.ts) (zero TypeScript package/file cycles, zero loose files in `src/` root, strict 4-layer DAG `{ shell, prefs } -> client -> domain`, 100% of `src/domain/` zero `gi://` imports, `src/client/` zero UI toolkit imports, mutual exclusion between `src/shell/` and `src/prefs/`, mandatory JSDoc/SPDX headers, and inverted `PopupDelegate`).
- **TS↔Python contract parity:** [test_architecture.py](../../runtime/tests/unit/test_architecture.py) verifies D-Bus identity constants, protocol major version, `KNOWN_EVENTS == EventPayloadMap == DURABLE_EVENTS | EPHEMERAL_EVENTS`, `TaskState`, `ConfigDoc` fields, and `PROVIDER_PROFILES` parity.
- **Documentation freshness:** [test_architecture.py](../../runtime/tests/unit/test_architecture.py) checks that every repo-relative link in key docs resolves on disk, every D-Bus method/auth tier/sync-async mode and event is documented in [ipc-protocol.md](../reference/ipc-protocol.md), and [database-schema.md](../reference/database-schema.md) matches `len(MIGRATIONS)`.
- **UI-only production bundle:** [check-bundle.js](../../scripts/check-bundle.js) asserts `dist/` contains no HTTP client (`gi://Soup`), no filesystem writes, no prod dev hooks, no provider transport URLs, and no synchronous Shell main-loop I/O in `dist/extension.js`.

## Verification Suites

| Suite | Command | Scope |
|---|---|---|
| Extension & TS contracts | `npm run check` | Unit + architecture tests, `tsc --noEmit` (incl. `tests/`), format, prod build, bundle guards |
| Runtime static checks | `npm run lint:runtime` | `ruff` (`E,F,W,B,BLE,ASYNC,PLE,PLW,S,SIM,UP,RUF,C901`) + `pyright` |
| Runtime tests (fast) | `cd runtime && env -u GSETTINGS_SCHEMA_DIR -u XDG_RUNTIME_DIR dbus-run-session -- uv run pytest -m "not voice_models"` | `unit/`, `integration/`, `process/`, and deterministic `voice/` suites |
| Runtime tests (full) | `cd runtime && env -u GSETTINGS_SCHEMA_DIR -u XDG_RUNTIME_DIR dbus-run-session -- uv run pytest` | Above plus live local ONNX voice & PipeWire AEC tests (`voice_models`) |
| Scripted agent evals | `npm run eval` | 28 world-scored end-to-end tasks |
| Nested GNOME Shell E2E | `scripts/e2e-stage1.sh`, `scripts/e2e-computer.sh` | Real Shell 50+ UI, agent, voice, computer-use, and kill-switch tests in private sessions |
| Release install lifecycle | `scripts/install-test.sh` | Wheel build, install, upgrade, locked-DB purge guard, uninstall, purge in a private home |
