# mei-runtime

The Python service behind the Mei GNOME Shell extension (ADR 0002). It owns conversations, tasks,
providers, and the store, and talks to the extension over the session bus as `com.andystmc.Mei1`
(ADR 0003). Architecture docs: `docs/architecture/architecture.md` and `docs/architecture/system-map.md`.

```bash
uv sync                                              # create .venv with dev tools
uv run pytest                                        # full unit, integration, process, and voice tests (needs dbus-run-session)
uv run pytest -m "not voice_models"                  # fast deterministic suite without local ONNX models
uv run ruff check src tests evals && uv run pyright  # lint and types (npm run lint:runtime)
uv run pytest --cov                                  # with coverage (npm run test:runtime:coverage)
uv run mei-runtime serve                             # run on the current session bus
uv run mei-runtime install-dev                       # register this checkout with systemd/D-Bus for your session
uv run mei-runtime schema                            # print the IPC protocol's JSON Schema
```

Layout under `src/mei/` (8-pillar architecture + `lifecycle/`):
- `domain/` — zero-dependency leaf (task/action state machines, frozen value types, constants, shared ports)
- `ops/` — operational plumbing (structured JSON logging/redaction, XDG paths, sibling `WriterLock`, `OnDemandResource`, background task tracking)
- `memory/` — persistence pillar (`store/` sole owner of SQLite WAL schema, migrations, typed views, and SQL; `secrets/` Secret Service keyring & DH session)
- `guardrails/` — Chain-of-Responsibility policy engine (`rules/*`), provenance/trust tracking, and `dir_fd` `PathRules`
- `models/` — LLM wire adapters (`providers/*`), HTTP transport & catalog discovery (`transport/*`), `ProviderFactory`, and `KeyScrubbingProvider` middleware
- `tools/` — 34 built-in capabilities (`builtin/*`), `Registry`, bubblewrap sandboxes (`sandbox/*`), OS adapters (`os/*`), and jailed `/usr/bin/python3` computer-use worker (`computer/*`)
- `agent/` — `Engine`, `ConversationJanitor`, `EventBus`, durable `TaskLoop` + `ActionExecutor` & crash recovery (`runner/*`), context assembly, streaming & policy decision bridge (`context/*`)
- `channels/` — external I/O boundaries: D-Bus service with centralized `AuthMiddleware`, handlers, peer checks, notices & screen lock (`dbus/*`), and nested voice subsystem (`voice/{audio,models,text,worker}`, `VoiceController`, `VoiceSessionState`)
- `lifecycle/` — user-scoped installer, setup assistant checks, and legacy GSettings/chat migration
- Root: `protocol.py` (IPC shapes), `app.py` (composition root), `__main__.py` (CLI)

Tests under `tests/` are grouped into `unit/`, `integration/`, `process/`, `voice/`, `support/`, `fixtures/`, and `e2e/`.
Data lives in `$XDG_DATA_HOME/mei/mei.db` (override with `MEI_DATA_DIR`).
