# 0047. Role-based module layout, explicit IPC auth tiers, typed events, and doc-freshness guards

Status: accepted
Date: 2026-12-01
Deciders: owner
Supersedes: 0046 (in part: `src/runtime/`, `src/providers/`, `src/utils/`, and `mei/desktop/` paths)
Superseded-by: —

## Context

Decision 0046 eliminated cross-package cycles and centralized SQL and sandbox helpers, but several top-level names still reflected historical growth rather than architectural responsibility: `src/runtime/` mixed D-Bus transport with pure client state reducers and the Shell computer-use chip; `runtime/src/mei/` had root-level utilities alongside `desktop/` and colliding filenames (`sandbox.py`, `paths.py`, `system.py`); `mei/ipc/service.py` held all 45 D-Bus handlers in one 521-line file with implicit caller checks; `Envelope.payload` in TypeScript was an untyped `Record<string, unknown>`; dark/light theme colors were split between `stylesheet.css` and five widget `set_style(...)` methods; and runtime tests lived in one flat directory.

## Decision

- **Extension `src/` layout:** Organize the GNOME Shell extension into `src/{app,ipc,model,panel,ui,prefs,platform}/` (with entrypoints `extension.ts`, `prefs.ts`, `dropWindow.ts` at root). `src/model/` is 100% pure (zero `gi://` or `resource://` imports); `src/ipc/` depends only on `src/platform/`; `src/platform/` has zero UI toolkit imports; `src/prefs/` never imports `src/ui/` or `src/panel/`.
- **Runtime `mei/` layout:** Group zero-dependency infrastructure helpers (`obs`, `paths`, `sandbox`, `ondemand`, `background`, `need`) into `mei/infra/`; keyring and DH transport into `mei/secrets/`; install/setup/legacy migration into `mei/lifecycle/`; rename `mei/desktop/` to `mei/system/` (with `exec_sandbox.py`, `status.py`) and `mei/policy/paths.py` to `mei/policy/path_rules.py`. Group `runtime/tests/` into `{support,unit,integration,process,voice}/` alongside `e2e/` and `fixtures/`.
- **Typed IPC contracts and explicit route auth tiers:** Model TypeScript `Envelope` in `src/ipc/protocol.ts` as a discriminated union (`EventPayloadMap`) over all 30 events. Split `mei/ipc/service.py` into `mei/ipc/handlers/{chat,config,memory,voice,computer}.py` where every route declares an explicit `AuthTier` (`public`, `shell_only`, `input_gated`, `conditional`). Inject narrow collaborator `Protocol`s (`VoiceService`, `DesktopService`, `PdfService`) into `RuntimeService` and type core `mei.store` projections with `TypedDict`s (`mei/store/views.py`).
- **Centralized CSS theming & structured log correlation:** Keep popup dark/light colors in `.mei-dark` / `.mei-light` rules in `stylesheet.css` (leaving inline overrides only for GNOME Shell's outer `PopupMenu` wrapper surfaces). Bind `conversation_id`, `task_id`, and `turn_id` via `contextvars` in `mei/infra/obs.py` during `TaskLoop` execution.
- **Automated drift prevention:** `runtime/tests/unit/test_architecture.py` verifies every repo-relative markdown link in primary docs resolves on disk and that `docs/reference/ipc-protocol.md` matches every live D-Bus method, its exact `AuthTier`, and every event in `DURABLE_EVENTS | EPHEMERAL_EVENTS`.

## Consequences

New modules have a single obvious home on both sides of the D-Bus boundary, static checks (`tsc`, `pyright`, expanded `ruff` rules including `SIM`/`UP`/`RUF`/`C901`) catch payload, type, and complexity regressions early, and IPC/documentation drift fails `pytest` automatically.
