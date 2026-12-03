# Contributing to Mei

Thank you for contributing to Mei. Mei is split into two cooperating pieces:

- **GNOME Shell 50+ extension (`src/`):** UI-only TypeScript/GJS bundled into `dist/` by `esbuild`.
- **Python 3.12+ runtime (`runtime/src/mei/`):** Unprivileged systemd user service owning SQLite persistence, LLM providers, policy, capabilities, voice, and computer use, speaking JSON over Session D-Bus (`com.andystmc.Mei1`).

Read [docs/architecture/architecture.md](docs/architecture/architecture.md) for the comprehensive system architecture and diagrams, [docs/architecture/system-map.md](docs/architecture/system-map.md) for the concise package map and verification suites, and [docs/architecture/coding-standards.md](docs/architecture/coding-standards.md) for OOP, typing, and documentation standards.

## Local Setup

Requirements: Node.js 20+, `uv`, `glib-compile-schemas` (`libglib2.0-bin`), and (for full runtime/E2E tests) `bubblewrap`, `dbus-run-session`, `gnome-keyring-daemon`, `dconf`, and `poppler-utils`.

```bash
npm install
cd runtime && uv sync --extra voice   # or `uv sync` without local ONNX voice extras
```

## Day-to-Day Commands

| Task | Command |
|---|---|
| Extension tests, typecheck, format, prod build & bundle check | `npm run check` |
| Single TS test file | `MEI_TEST_PATTERN=<name> npm test` |
| Runtime lint (`ruff`) & typecheck (`pyright`) | `npm run lint:runtime` |
| Fast deterministic runtime test suite | `cd runtime && env -u GSETTINGS_SCHEMA_DIR -u XDG_RUNTIME_DIR dbus-run-session -- uv run pytest -q -m "not voice_models"` |
| Full runtime test suite (incl. local ONNX voice models) | `cd runtime && env -u GSETTINGS_SCHEMA_DIR -u XDG_RUNTIME_DIR dbus-run-session -- uv run pytest -q` |
| Scripted end-to-end agent evals (28 tasks) | `npm run eval` |
| Shell script syntax check | `for f in install.sh scripts/*.sh scripts/lib/*.sh; do bash -n "$f"; done` |
| Nested GNOME Shell E2E (UI + computer use) | `scripts/e2e-stage1.sh` and `scripts/e2e-computer.sh` |
| Private-home wheel install/upgrade/purge test | `scripts/install-test.sh` |
| Regenerate protocol fixtures after changing `protocol.py` | `cd runtime && uv run python tests/make_fixtures.py` |

## Architectural & Quality Invariants

Changes must preserve the automated checks enforced in CI ([.github/workflows/check.yml](.github/workflows/check.yml)):

1. **Acyclic boundaries:**
   - Extension (`tests/architecture.test.ts`): zero loose files at `src/` root; zero package/file cycles across `{ shell, prefs } -> client -> domain`; `src/domain/` is 100% pure (zero `gi://` or `resource://`); `src/client/` never imports UI toolkits; `src/shell/` and `src/prefs/` never import each other.
   - Runtime (`runtime/tests/unit/test_architecture.py`): zero package cycles across the 8 pillars (`channels, lifecycle → agent → { models, tools, guardrails, memory } → ops → domain`); `mei.domain` has zero internal `mei.*` imports; `mei.ops` may import only `mei.domain`; lower layers never import upward; all SQL lives strictly inside `mei.memory.store`.
2. **TS↔Python contract parity:** Changing D-Bus constants, events, `TaskState`, `Config`, or provider profiles requires updating both sides (`runtime/src/mei/protocol.py` / `src/domain/contracts/protocol.ts` / `src/domain/state/providers.ts`) and updating [docs/reference/ipc-protocol.md](docs/reference/ipc-protocol.md).
3. **UI-only production bundles:** `scripts/check-bundle.js` fails the build if `dist/` gains HTTP clients, file writes, provider transport URLs, dev hooks, or synchronous main-loop I/O in `dist/extension.js`.
4. **System Python compatibility for `mei.tools.computer.worker`:** The jailed computer-use worker executes under `/usr/bin/python3` with system PyGObject (no third-party packages like `msgspec`). Keep `mei/tools/__init__.py`, `mei/tools/computer/{__init__,geometry,wire}.py`, and `mei/tools/computer/worker/*` stdlib + PyGObject only.
5. **Comment discipline:** Document module responsibilities, public interfaces, state transitions, and OS/security invariants concisely. Avoid boilerplate comments on self-evident code.
6. **Never commit secrets or generated artifacts:** Keep `.env`, `dist/` edits, and local caches out of commits. Accepted ADRs in [docs/decisions/](docs/decisions/) are immutable—supersede with a new numbered ADR instead of rewriting history.

## Where to Add Things

| Adding a… | Primary files to update | Verification |
|---|---|---|
| **New capability (tool)** | Add class under `runtime/src/mei/tools/builtin/`, declare `Effects` & `resources()`, register in `runtime/src/mei/tools/builtin/catalog.py` (and `tools/registry.py` if new adapter needed) | `pytest tests/integration/test_capabilities.py tests/unit/test_policy.py tests/unit/test_properties.py` |
| **Provider profile** | Add `Profile` in `runtime/src/mei/models/providers/profiles.py`, wire transport in `models/factory.py`/`models/transport/catalog.py`, mirror UI metadata in `src/domain/state/providers.ts` & `src/domain/state/providerTypes.ts` | `npm run check` + `pytest tests/unit/test_architecture.py tests/unit/test_providers.py` |
| **Voice engine / model** | Register pinned artifact & checksum in `runtime/src/mei/channels/voice/models/registry.py` / `models/store.py`, wire loader in `worker/local.py` or `cloud.py` | `pytest tests/voice/test_voice_engines.py tests/voice/test_voice_controller_deterministic.py` |
| **Large-page viewer** | Add viewer widget under `src/shell/views/viewers/`, route by file kind in `src/domain/state/viewerKind.ts` and `src/shell/views/viewers/index.ts` | `npm run check` (incl. `tests/largePage.test.ts`) |
| **SQLite migration** | Append a new SQL entry at the end of `MIGRATIONS` in `runtime/src/mei/memory/store/migrations.py` (never edit prior entries), update `runtime/src/mei/memory/store/` helpers and [docs/reference/database-schema.md](docs/reference/database-schema.md) | `pytest tests/unit/test_store.py tests/unit/test_architecture.py` |
