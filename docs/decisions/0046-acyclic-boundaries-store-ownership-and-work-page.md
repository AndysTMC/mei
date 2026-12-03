# 0046. Acyclic module boundaries, store SQL ownership, shared jails, and work-page controls

Status: accepted
Date: 2026-12-01
Deciders: owner
Supersedes: 0034 (in part: permanently disabled Take over button on the work page)
Superseded-by: —

## Context

Over the first six stages, cross-package shortcuts accumulated in both the Python runtime and the GNOME Shell extension: circular imports between `store`, `core`, `policy`, `capabilities`, and `desktop`; raw SQL queries scattered across `core/`, `voice/`, `setup.py`, and `legacy.py`; four separate bubblewrap builders and three `pw-dump` readers; TypeScript cycles between `src/runtime/`, `src/ui/`, `src/panel/`, and `src/prefs/`; and an always-disabled `'Take over'` placeholder button on the computer-use work page (decision 0034).

## Decision

- **Zero-dependency Python domain leaf (`mei.domain`):** State machines (`states.py`), value types (`types.py`), and port protocols (`ports.py`) live in `mei.domain` with zero imports from other `mei.*` packages, breaking all runtime package cycles.
- **Single SQL owner (`mei.store`):** All SQL statements (`SELECT`, `INSERT`, `UPDATE`, `DELETE`) live exclusively in `runtime/src/mei/store/`, with column allowlists on dynamic updates, chunked `IN (...)` queries, set-based bulk deletes, and bounded journal pruning.
- **Shared sandbox and PipeWire adapters:** Bubblewrap and `systemd-run --scope` builders share `mei.sandbox`; PipeWire `pw-dump` graph inspection shares `mei.desktop.pipewire`; `.desktop` entry parsing shares `mei.desktop.apps`.
- **Lean acyclic frontend (`src/app/`, `src/utils/sources.ts`):** Shell orchestration (`controller.ts`, `devHooks.ts`) lives in `src/app/` and `SourceSet` lives in `src/utils/sources.ts`, keeping `src/runtime/` free of `ui/`/`panel/` imports and `src/prefs/` free of GNOME Shell `ui/` imports, with zero TypeScript package or file cycles.
- **Automated architectural and parity guards:** `runtime/tests/test_architecture.py` and `tests/architecture.test.ts` enforce acyclic graphs, layering rules, store-only SQL, and lightweight TS↔Python protocol/event/config/provider parity on every test run.
- **Work-page controls:** Remove the permanently disabled `'Take over'` button from `src/ui/popup/workPage.ts` until a hidden session exists to back it; the page keeps **Pause / Go on** and **Stop**.

## Consequences

Any new cycle, raw SQL outside `mei.store`, `prefs → ui` import, `gi://` leak into pure TS modules, or TS↔Python protocol/provider drift fails `npm run check` or `pytest` immediately. The current layout is summarized in `docs/architecture/system-map.md`.
