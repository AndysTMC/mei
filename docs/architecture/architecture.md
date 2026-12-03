# Mei Comprehensive System Architecture

This document is the complete technical architecture reference for **Mei**: a desktop-native AI assistant split between a UI-only **GNOME Shell 50+ extension** (`src/`, TypeScript/GJS) and an unprivileged **Python 3.12+ systemd user service** (`runtime/src/mei/`), communicating over Session D-Bus (`com.andystmc.Mei1`, protocol `2.5`).

Related guides:
- [System Map](system-map.md) — quick overview and verification suite commands
- [Coding & Architecture Standards](coding-standards.md) — module conventions, OOP contracts, and documentation rules
- [Request Lifecycle](request-lifecycle.md) — condensed lifecycle invariants
- [Security Model](security-model.md) — threat model, auth tiers, and OS containment
- [IPC Protocol Reference](../reference/ipc-protocol.md) — all 45 D-Bus methods, 30 events, `ShellBridge`, and `ControlRevoked`
- [Database Schema Reference](../reference/database-schema.md) — all 17 SQLite tables, 3 FTS5 indexes, and 11 migrations
- [Architecture Decision Records](../decisions/_index.md) — 46 immutable design records (`0001`–`0047`)

---

## 1. System Overview & Process Topology

Mei enforces a strict privilege and fault-isolation split across cooperating local processes (ADRs 0002–0003, 0011, 0018, 0022–0023, 0027):

1. **GNOME Shell extension (`dist/extension.js`)** runs inside `gnome-shell` and owns only presentation, keybindings, notifications, the reverse `ShellBridge`, and the computer-use kill switch. It holds zero canonical state, makes zero HTTP requests, and performs zero filesystem writes or synchronous main-loop I/O.
2. **GTK4/Adwaita Preferences (`dist/prefs.js`)** runs in GNOME Extensions' separate preferences process, reading/writing runtime settings over D-Bus and storing API keys directly in GNOME Keyring via `libsecret`.
3. **Drop Helper (`dist/dropWindow.js`)** is a standalone proximity-gated GJS process launched lazily when a drag approaches the top-bar indicator, forwarding validated paths/text back to the Shell over stdout.
4. **Mei Runtime (`mei-runtime`, systemd user service)** owns the SQLite WAL database, single-writer lock, LLM provider clients, deterministic policy engine, durable task loop, capability execution, and supervised jailed workers.
5. **Isolated Workers & Jails:**
   - **Command Sandbox (`bubblewrap` + `systemd-run --user --scope` + `inotify`):** runs one-shot shell commands with `dir_fd`-pinned folder mounts, masked secret subpaths, optional network disabled by default, and live secret-appearance termination.
   - **Voice Worker (`bubblewrap`, no network, no home):** runs `sherpa-onnx` (GTCRN denoiser, Silero VAD, Kroko STT, KWS wake word, Piper/Kokoro TTS) and PipeWire audio I/O; optionally spawns an on-demand CUDA **GPU Kokoro** subprocess that exits after idle timeout.
   - **Computer-Use Worker (`bubblewrap` + `xdg-dbus-proxy`, `/usr/bin/python3` + system PyGObject):** speaks AT-SPI and XDG `RemoteDesktop`/`ScreenCast` portals behind a filtered bus with short renewing input leases and a direct Shell kill-switch signal.
   - **PDF Worker (`bubblewrap` + `systemd-run`):** executes `pdfinfo`, `pdftotext`, and `pdftoppm` read-only with strict memory/CPU/task caps.

```mermaid
flowchart TD
    subgraph UserSession["User Desktop Session (Wayland / GNOME Shell 50+)"]
        Shell["GNOME Shell Extension (dist/extension.js)\nPanel Indicator, Popup, VoiceBar, LargePage,\nComputerControl, ShellBridge"]
        Drop["Drop Helper (dist/dropWindow.js)\nProximity-gated DnD target"]
        Prefs["GTK4 / Adwaita Settings (dist/prefs.js)\n4 HIG Tabs + Setup Assistant"]
        Keyring["Secret Service Keyring\n(org.freedesktop.secrets)"]
        ScreenSaver["GNOME ScreenSaver\n(org.gnome.ScreenSaver)"]
        DesktopApps["Desktop Apps & Windows\n(AT-SPI + XDG Portals + PipeWire)"]
    end

    subgraph RuntimeProc["mei-runtime (Python 3.12+ asyncio systemd user service)"]
        DBusSvc["RuntimeService + AuthMiddleware\ncom.andystmc.Mei1 (45 methods, 30 events)"]
        Core["Agent Engine, TaskLoop, ActionExecutor,\nEventBus & ConversationJanitor"]
        Policy["GuardrailEngine (4-Rule Chain)\n+ PathRules + Provenance"]
        Store["SQLite WAL Store + FTS5\n($XDG_DATA_HOME/mei/mei.db)"]
        Models["ProviderFactory + KeyScrubbingProvider\n+ Routed HTTP Clients"]
        VoiceCtrl["VoiceController + VoiceSessionState\n+ CloudSpeech Fallback"]
        DeskCtrl["Desktop Controller\n(Lease + Generation Fence)"]
    end

    subgraph Jails["OS-Contained Child Processes (bubblewrap)"]
        CmdJail["Command Sandbox\nbwrap --bind-fd + systemd-run + inotify"]
        VoiceJail["Voice Worker (no net, no home)\nPipeWire + sherpa-onnx"]
        GpuProc["On-Demand GPU Kokoro\n(CUDA child, idle sleep)"]
        CompJail["Computer Worker (/usr/bin/python3)\nbwrap + xdg-dbus-proxy + PyGObject"]
        PdfJail["PDF Jail (read-only bwrap)\npdfinfo / pdftotext / pdftoppm"]
    end

    subgraph External["External / Local Endpoints"]
        CloudAPI["Cloud LLM & Speech APIs\n(OpenAI, Anthropic, Gemini, Groq, etc.)"]
        LocalAPI["Local Inference Servers\n(Ollama, llama.cpp, LM Studio)"]
    end

    Drop -->|"validated drop lines (stdout)"| Shell
    Shell <-->|"D-Bus Runtime RPC & Event signals"| DBusSvc
    Prefs <-->|"D-Bus Runtime RPC & Event signals"| DBusSvc
    DBusSvc -->|"ShellBridge RPC (9 methods)"| Shell
    Shell -.->|"ControlRevoked broadcast (bypasses runtime)"| CompJail
    Prefs <-->|"libsecret (API keys)"| Keyring
    DBusSvc <--> Core
    Core --> Policy
    Core <--> Store
    Core --> Models
    Core <--> VoiceCtrl
    Core <--> DeskCtrl
    Models <-->|"DH-encrypted Secret Service"| Keyring
    ScreenSaver -->|"ActiveChanged / GetActive"| VoiceCtrl
    ScreenSaver -->|"ActiveChanged / GetActive"| DeskCtrl

    Core --> CmdJail
    Core --> PdfJail
    VoiceCtrl <-->|"JSON-lines stdin/stdout"| VoiceJail
    VoiceJail <-->|"JSON-lines stdin/stdout"| GpuProc
    VoiceJail <-->|"PipeWire socket"| DesktopApps
    DeskCtrl <-->|"JSON-lines stdin/stdout + 250ms lease"| CompJail
    CompJail <-->|"Filtered AT-SPI & Portal bus"| DesktopApps

    Models -->|"Proxy-aware HTTPS"| CloudAPI
    Models -->|"Direct loopback HTTP"| LocalAPI
    VoiceCtrl -->|"Cloud STT/TTS (when opted in)"| CloudAPI
```

---

## 2. Python Runtime 8-Pillar Architecture (`runtime/src/mei/`)

The runtime is structured into **8 architectural pillars plus `lifecycle/`**, wired together by a single composition root ([app.py](../../runtime/src/mei/app.py)). Dependency direction is a strict one-way DAG enforced on every test run by [test_architecture.py](../../runtime/tests/unit/test_architecture.py).

### 2.1 Package Dependency DAG

```mermaid
flowchart LR
    App["app.py / __main__.py\n(Composition Root & CLI)"]
    Channels["channels/\ndbus/ + voice/"]
    Lifecycle["lifecycle/\ninstall, setup, legacy"]
    Agent["agent/\nengine, janitor, events,\nrunner/, context/"]
    Models["models/\nfactory, providers/,\ntransport/, middleware/"]
    Tools["tools/\nbuiltin/, sandbox/,\nos/, computer/"]
    Guardrails["guardrails/\nengine, rules/,\npath_rules, provenance"]
    Memory["memory/\nstore/ (SQLite),\nsecrets/ (Keyring)"]
    Ops["ops/\nlogging, runtime"]
    Domain["domain/\nstates, types, constants,\nports (Zero-I/O Leaf)"]
    Proto["protocol.py\n(Wire DTOs & Events)"]

    App --> Channels
    App --> Lifecycle
    App --> Agent
    App --> Models
    App --> Tools
    App --> Memory
    App --> Ops

    Channels --> Agent
    Channels --> Lifecycle
    Channels --> Memory
    Channels --> Models
    Channels --> Tools
    Channels --> Ops

    Lifecycle --> Memory
    Lifecycle --> Models
    Lifecycle --> Tools
    Lifecycle --> Ops

    Agent --> Models
    Agent --> Tools
    Agent --> Guardrails
    Agent --> Memory
    Agent --> Ops

    Tools --> Guardrails
    Tools --> Ops
    Models --> Ops
    Guardrails --> Ops
    Memory --> Ops

    Ops --> Domain
    Tools --> Domain
    Models --> Domain
    Guardrails --> Domain
    Memory --> Domain
    Agent --> Domain
    Channels --> Domain
    Proto --> Domain
```

**Enforced invariants (`test_architecture.py`):**
- Zero package cycles across all modules under `runtime/src/mei/`.
- `mei.domain` has zero internal `mei.*` imports and zero I/O.
- `mei.ops` imports only `mei.domain` (and stdlib).
- Lower pillars (`memory`, `guardrails`, `models`, `tools`, `agent`) never import upward.
- Every SQL statement lives strictly inside `mei.memory.store`.
- Every `.py` module declares a module docstring, and no `__init__.py` re-export shadows a sibling submodule.

### 2.2 Pillar & Module Inventory

| Pillar | Subpackages / Key Files | Primary Responsibility | Key Invariants |
|---|---|---|---|
| **`domain/`** | `states.py`, `types.py`, `constants.py`, `ports.py` | State enums (`TaskState`, `Execution`, `Verification`, `Disposition`), frozen `Effects`/`Resource`/`ActionResult`, grouped `@final` limit namespaces, shared ABCs/Protocols (`SecretStore`, `ScreenLockTarget`, `LogRedactor`, `Runner`, `BridgePort`, `DesktopPort`, `MemoryPort`, `Notifier`) | Zero internal imports, zero I/O |
| **`ops/`** | `logging.py`, `runtime.py` | Structured JSON logging with `contextvars` correlation, `DefaultLogRedactor` & `scrub_secret()`, `RECENT` ring buffer, XDG paths, sibling `WriterLock`, `OnDemandResource[T]`, `spawn()`/`drain()`, `need()` | Imports `domain` + stdlib only |
| **`memory/`** | `store/{db,migrations,repo,agent,memory,views}.py`, `secrets/{keyring,dh_session}.py` | Single-writer SQLite WAL store, 11 forward-only migrations, typed row views, FTS5 search, `pending_deletes` queue; DH-encrypted Secret Service keyring adapter | Sole owner of SQL; single-threaded DB access |
| **`guardrails/`** | `base.py`, `engine.py`, `rules/{blocklist,risk_floor,grant,preset}.py`, `path_rules.py`, `provenance.py` | Deterministic 4-rule Chain-of-Responsibility policy engine, protected/sensitive path classification, argument provenance & taint rules | Authority strictly outside LLM; fail-closed |
| **`models/`** | `base.py`, `factory.py`, `middleware/scrubbing.py`, `transport/{http,catalog}.py`, `providers/{profiles,anthropic,gemini,openai_chat,openai_normalize,ollama,sse,fake}.py` | `ProviderFactory`, `ModelProvider` adapters, proxy-aware cloud vs. loopback HTTP clients, same-origin model discovery, `ConfiguredOriginGuard`, prefix-aware `KeyScrubbingProvider` | Re-checks endpoint origin after keyring lookup; pre-stream retries only |
| **`tools/`** | `base.py`, `registry.py`, `builtin/*`, `sandbox/{builder,runner}.py`, `os/*`, `computer/{controller,geometry,jail,wire,worker/*}` | 34 built-in capabilities, `dir_fd` TOCTOU-safe filesystem ops (`fs_at.py`), `bubblewrap` + `inotify` command runner, GNOME/PipeWire/MPRIS/PDF OS adapters, jailed `/usr/bin/python3` computer-use worker | `computer/worker/` stays stdlib + PyGObject only |
| **`agent/`** | `base.py`, `engine.py`, `events.py`, `janitor.py`, `runner/{loop,executor,ledger,finish,recovery}.py`, `context/{assembler,decide,ending,memories,prompt,remember,streaming}.py` | `Engine` command facade, `EventBus` fanout, `ConversationJanitor` (retention, journal pruning, durable disk sweeps), `TaskLoop` + `ActionExecutor`, crash reconciliation, privacy-filtered context assembly & streaming | Commands are synchronous + idempotent; waiting is persisted state |
| **`channels/`** | `dbus/{service,auth,peers,bridge,notices,screen,ports,dbus_patch,handlers/*}.py`, `voice/{controller,state,cloud,jail,wire,audio/*,models/*,text/*,worker/*}` | Session D-Bus server (`RuntimeService`) + centralized `AuthMiddleware`, Shell peer verification, screen-lock fail-closed fanout, detached notices; full voice controller & jailed PipeWire/ONNX worker | Every D-Bus route declares an explicit `AuthTier`; lock fanout fails closed |
| **`lifecycle/`** | `install.py`, `setup.py`, `legacy.py` | User-scoped systemd/D-Bus/extension installer, setup probes/apply, one-time legacy v1 GSettings/chat/keyring migrator | Stops running runtime before replacing/removing uv tool; never overwrites newer keyring keys |
| **Root** | `protocol.py`, `app.py`, `__main__.py` | `msgspec.Struct` wire DTOs, event sets, JSON Schema export; composition root with deterministic `try/finally` drain; CLI (`serve`, `install`, `uninstall`, `install-dev`, `uninstall-dev`, `purge-keys`, `schema`) | `PROTOCOL_MAJOR = 2`, minor `5`; clean signal & bus-disconnect shutdown |

### 2.3 Core Runtime OOP Contracts

```mermaid
classDiagram
    class EventPublisher {
        <<Protocol>>
        +publish(events)
        +publish_ephemeral(event)
    }
    class EventBus {
        -sinks: tuple~EventPublisher~
        +publish(events)
        +publish_ephemeral(event)
    }
    class RuntimeService {
        +routes: dict~str, Route~
        +start()
        +close(timeout)
        +publish(events)
        +publish_ephemeral(event)
    }
    class AuthMiddleware {
        -auth: DbusAuthenticator
        +wrap(method, route)
    }
    class Engine {
        +store: Store
        +publisher: EventPublisher
        +submit_input(args)
        +resolve_approval(args, decided_by)
        +answer_input(args)
        +pause(args)
        +resume(args)
        +cancel(args)
        +recover()
    }
    class TaskLoop {
        +run(task_id)
    }
    class ActionExecutor {
        +execute(action, capability)
    }
    class ConversationJanitor {
        +apply_retention()
        +sweep_pending_deletes()
        +prune_journals()
    }
    class GuardrailEngine {
        -rules: tuple~PolicyRule~
        +decide(subject)
    }
    class PolicyRule {
        <<abstract>>
        +evaluate(subject)*
    }
    class BlocklistRule
    class RiskFloorRule
    class GrantRule
    class PresetRule
    class ProviderFactory {
        -origin_guard: OriginGuard
        +create(cfg, configured_url)
    }
    class ModelProvider {
        <<abstract>>
        +label: str
        +model: str
        +stream(request)*
    }
    class KeyScrubbingProvider {
        -inner: Provider
        -secret: str
        +stream(request)
    }
    class Capability {
        <<abstract>>
        +name: str
        +effects(p, env)
        +resources(p, env)
        +describe(p, env)*
        +run(p, ctx)
        +verify(p, res, ctx)
        +probe(p, ctx)
    }
    class SecretStore {
        <<abstract>>
        +lookup_provider_key(id)*
        +store_provider_key(id, key)*
        +lookup_secret(name)*
        +store_secret(name, label, val)*
    }
    class KeyringSecretStore
    class ScreenLockTarget {
        <<abstract>>
        +apply_lock(locked)*
        +set_locked(locked)*
    }
    class VoiceController
    class Desktop

    EventPublisher <|.. EventBus
    EventPublisher <|.. RuntimeService
    EventPublisher <|.. VoiceController
    RuntimeService --> AuthMiddleware
    RuntimeService --> Engine
    Engine --> EventPublisher
    Engine --> TaskLoop
    Engine --> ConversationJanitor
    TaskLoop --> ActionExecutor
    TaskLoop --> GuardrailEngine
    TaskLoop --> ProviderFactory
    ActionExecutor --> Capability
    GuardrailEngine --> PolicyRule
    PolicyRule <|-- BlocklistRule
    PolicyRule <|-- RiskFloorRule
    PolicyRule <|-- GrantRule
    PolicyRule <|-- PresetRule
    ProviderFactory --> ModelProvider
    ModelProvider <|-- KeyScrubbingProvider
    SecretStore <|-- KeyringSecretStore
    ScreenLockTarget <|-- VoiceController
    ScreenLockTarget <|-- Desktop
```

---

## 3. GNOME Shell Extension 4-Layer Architecture (`src/`)

The frontend compiles into three readable, unminified ES modules via [esbuild.js](../../esbuild.js) (`dist/extension.js`, `dist/prefs.js`, `dist/dropWindow.js`) with `__DEV__` dead-code elimination stripping `devHooks.ts` from production bundles.

### 3.1 Strict 4-Layer DAG & Build Outputs

```mermaid
flowchart LR
    subgraph Bundles["esbuild Outputs (dist/)"]
        ExtOut["dist/extension.js\n(GNOME Shell process)"]
        DropOut["dist/dropWindow.js\n(Standalone GJS helper)"]
        PrefsOut["dist/prefs.js\n(GTK4 / Adw process)"]
    end

    subgraph Layers["Strict 4-Layer Source DAG (src/)"]
        Shell["src/shell/\nextension.ts, dropWindow.ts, bridge.ts,\npresenters/, panel/, views/"]
        Prefs["src/prefs/\nprefs.ts, base.ts, setupAssistant.ts,\npages/ (4 HIG tabs), subpages/, widgets.ts"]
        Client["src/client/\ndbus/ (client, settings),\nkeyring/ (keyring), glib/ (logger, sources)"]
        Domain["src/domain/\ncontracts/ (protocol, constants, interfaces),\nstate/ (13 pure modules), markdown/ (4 modules)"]
    end

    ExtOut -.->|"entry: src/shell/extension.ts"| Shell
    DropOut -.->|"entry: src/shell/dropWindow.ts"| Shell
    PrefsOut -.->|"entry: src/prefs/prefs.ts"| Prefs

    Shell --> Client
    Shell --> Domain
    Prefs --> Client
    Prefs --> Domain
    Client --> Domain
```

**Enforced frontend invariants (`tests/architecture.test.ts` + `scripts/check-bundle.js`):**
- Zero loose `.ts` files in `src/` root; zero package-level or file-level cycles.
- `src/domain/` is 100% pure TypeScript (zero `gi://` or `resource://` imports).
- `src/client/` never imports GNOME Shell (`St`, `Clutter`, `Meta`, `Shell`) or GTK4/Adwaita (`Gtk`, `Adw`).
- `src/shell/` and `src/prefs/` never import each other.
- `dist/` contains zero HTTP clients (`gi://Soup`), zero file writes, zero provider URLs, zero prod dev hooks, and zero synchronous main-loop I/O in `dist/extension.js`.

### 3.2 Shell MVP Presenters, Views & Preferences Structure

```mermaid
flowchart TD
    Ext["src/shell/extension.ts\n(Composition Root, Keybindings, Lifecycle)"]
    Client["RuntimeClient\n(D-Bus Transport & Reconnect)"]
    Settings["RuntimeSettings\n(CAS Config Mirror)"]
    Bridge["ShellBridge\n(Reverse D-Bus Service)"]
    Chip["ComputerControl\n(Top-bar Chip + Kill Switch)"]
    Indicator["MeiIndicator + DropZone\n(Proximity-gated dropWindow.js)"]

    subgraph Presenters["MVP Presenters (src/shell/presenters/)"]
        ChatCtrl["ChatController\n(Navigation, Projection, RPCs)"]
        DraftP["DraftPresenter\n(Per-Chat Draft & Attachment Isolation)"]
        VoiceP["VoicePresenter\n(Live, Dictation, Read-Aloud, VOI-101 Scope)"]
        WorkP["WorkPresenter\n(WorkPage, FIFO Picture Cache, Pause Latch)"]
    end

    subgraph PureState["Pure Domain Projection (src/domain/state/)"]
        Proj["Projection\n(Seq Tracking, Gap Detection, Streams)"]
        Timeline["buildTimeline + pendingInteraction\n(O(N) Linear Projection)"]
        VoiceModel["voiceBarModel + voice.ts\n(Reduced-Motion-Aware Bar Physics)"]
    end

    subgraph Views["GNOME Shell St Views (src/shell/views/)"]
        Popup["ChatPopup (Inverted PopupDelegate)\nHeader + HistoryPanel + MessageList + Composer + VoiceBar"]
        Markdown["Native St Markdown Renderer\n(Bounded Actors, Tables, Code, Math)"]
        Large["LargePage (FileViewer Strategy)\nImageViewer | PdfViewer | TextViewer | FileInfo | WorkPage"]
    end

    subgraph PrefsApp["GTK4 / Adw Settings (src/prefs/)"]
        PrefsRoot["prefs.ts (4 HIG Tabs)\nGeneral | Assistant | Safety | Logs\n+ Lazy Subpages + SetupAssistant"]
    end

    Ext --> Client
    Ext --> Settings
    Ext --> Bridge
    Ext --> Chip
    Ext --> Indicator
    Ext --> ChatCtrl
    Ext --> Popup

    ChatCtrl --> DraftP
    ChatCtrl --> VoiceP
    ChatCtrl --> WorkP
    ChatCtrl --> Proj
    Proj --> Timeline
    ChatCtrl --> Popup
    Popup -->|"PopupDelegate callbacks"| Ext
    Popup --> Markdown
    Popup --> VoiceModel
    Popup --> Large

    PrefsRoot <--> Client
    PrefsRoot <--> Settings
```

---

## 4. Inter-Process Communication & Wire Protocols

Mei uses four purpose-built local IPC channels, all strictly scoped to the user's session:

| Channel | Endpoint / Transport | Direction | Auth / Isolation |
|---|---|---|---|
| **Runtime D-Bus API** | `com.andystmc.Mei1` at `/com/andystmc/Mei1` (`com.andystmc.Mei1.Runtime`), `(s) -> (s)` JSON + `Event(s)` unicast signals | Extension / Prefs ↔ Runtime | 45 methods across 4 `AuthTier`s (`public`, `shell_only`, `input_gated`, `conditional`) enforced centrally by `AuthMiddleware` |
| **Reverse `ShellBridge`** | `/com/andystmc/Mei1/ShellBridge` (`com.andystmc.Mei1.ShellBridge`), `(s) -> (s)` JSON | Runtime → Extension | Verified `org.gnome.Shell` registration on `Hello`; Extension accepts calls only from the current unique owner of `com.andystmc.Mei1` |
| **Direct Kill Switch** | `/com/andystmc/Mei1/Control` (`com.andystmc.Mei1.Control`), broadcast `ControlRevoked(s)` | Extension → Computer Worker | Allowed through `xdg-dbus-proxy` filter; worker accepts only from `org.gnome.Shell`'s unique bus name |
| **Jailed Worker Pipes** | Private stdin/stdout newline-delimited JSON (`voice/wire.py`, `computer/wire.py`, `gpu_speaker.py`) | Runtime ↔ Workers | Inherited pipe FDs across `bubblewrap` boundary; zero sockets or network inside worker jails |

### 4.1 Startup, Atomic `Attach`, Event Replay & Gap Recovery

`Attach` executes synchronously on the runtime's single-threaded `asyncio` loop so that registering the client, reading `last_seq`, and queuing either incremental replay events (up to `MAX_REPLAY_EVENTS = 5000`) or a fresh snapshot happens atomically before any newer `Event` signal can be dispatched.

```mermaid
sequenceDiagram
    autonumber
    participant Shell as Extension (RuntimeClient + Projection)
    participant Bus as Session D-Bus
    participant Svc as RuntimeService (AuthMiddleware)
    participant Store as SQLite Store

    Shell->>Bus: WatchName(com.andystmc.Mei1)
    Shell->>Svc: Hello(protocol=[2,5], kind="shell", bridge_path)
    Svc->>Bus: Verify org.gnome.Shell + /proc/pid/exe
    Svc-->>Shell: HelloReply(protocol=[2,5], version, epoch)
    Note over Shell: Buffer incoming Event signals while attaching
    Shell->>Svc: Attach(after_seq=N, scope="all")
    Svc->>Store: Read snapshot or events WHERE seq > N (sync, atomic)
    Svc-->>Shell: AttachReply(mode="replay" | "snapshot", seq=M, events/snapshot, streams)
    Note over Shell: Apply AttachReply, then drain buffered events with seq > M
    loop Live Session
        Svc-->>Shell: Unicast Signal Event(Envelope JSON)
        alt Envelope valid & seq == last_seq + 1 (or ephemeral seq=null)
            Shell->>Shell: Projection.apply(event) -> rebuild timeline & UI
        else Gap detected (seq > last_seq + 1)
            Shell->>Svc: Re-Attach(after_seq=last_seq) to resync
        else Unknown event with required=true
            Shell->>Shell: Mark status="incompatible" and halt projection
        end
    end
```

---

## 5. Agent Execution Engine, State Machines & Crash Recovery

Every user request becomes a durable **Task** with an append-only **Action Ledger**. Waiting for user input or approval is a persisted database state, never a parked coroutine, so runtime restarts and Shell reloads recover deterministically.

### 5.1 Task State Machine (`mei/domain/states.py:TaskState`)

```mermaid
stateDiagram-v2
    [*] --> ACCEPTED: SubmitInput (SQLite Tx)
    ACCEPTED --> RUNNING: Scheduler acquires conversation slot
    ACCEPTED --> CANCELLED: Cancel before start

    RUNNING --> WAITING_APPROVAL: GuardrailEngine returns ask
    RUNNING --> WAITING_INPUT: ask_user / budget continue / password handoff / in_doubt
    RUNNING --> WAITING_RESOURCE: Pause / capability busy (user moving mouse)
    RUNNING --> VERIFYING: Model calls task.finish
    RUNNING --> CANCEL_REQUESTED: Cancel while active
    RUNNING --> INTERRUPTED: Crash or shutdown mid-turn
    RUNNING --> COMPLETED: Final text reply (no pending batch)
    RUNNING --> FAILED: Unrecoverable provider or loop error

    WAITING_APPROVAL --> RUNNING: ResolveApproval (allow or deny)
    WAITING_APPROVAL --> CANCELLED: Cancel
    WAITING_INPUT --> RUNNING: AnswerInput
    WAITING_INPUT --> CANCELLED: Cancel
    WAITING_RESOURCE --> RUNNING: Resume / resource ready
    WAITING_RESOURCE --> CANCELLED: Cancel
    INTERRUPTED --> RUNNING: Resume (manual, never auto-resent)
    INTERRUPTED --> CANCELLED: Cancel

    VERIFYING --> COMPLETED: All checked criteria pass (or reported)
    VERIFYING --> RUNNING: Verification failed & finish attempts remain
    VERIFYING --> BLOCKED: Verification failed or open issues remain

    CANCEL_REQUESTED --> CANCELLED: Loop unwinds cleanly

    COMPLETED --> [*]
    BLOCKED --> [*]
    CANCELLED --> [*]
    FAILED --> [*]
```

### 5.2 Action Execution State Machine (`mei/domain/states.py:Execution`)

```mermaid
stateDiagram-v2
    [*] --> PROPOSED: Batch recorded with assistant message
    PROPOSED --> REJECTED: Malformed / invalid tool arguments
    PROPOSED --> POLICY_DENIED: GuardrailEngine returns deny
    PROPOSED --> AWAITING_APPROVAL: GuardrailEngine returns ask
    PROPOSED --> AUTHORIZED: GuardrailEngine returns allow

    AWAITING_APPROVAL --> AUTHORIZED: User clicks Allow (once / task / always)
    AWAITING_APPROVAL --> DENIED: User clicks Deny
    AWAITING_APPROVAL --> EXPIRED: Approval timed out
    AWAITING_APPROVAL --> SUPERSEDED: Task cancelled or restarted

    AUTHORIZED --> SKIPPED: Cancelled or paused before start
    AUTHORIZED --> STARTED: ActionExecutor begins capability.run()

    STARTED --> SUCCEEDED: Capability returns ok (+ optional postcondition verify)
    STARTED --> FAILED: Capability raises error or postcondition fails
    STARTED --> CANCELLED: Cancelled mid-execution
    STARTED --> IN_DOUBT: Runtime crashed while STARTED

    IN_DOUBT --> SUCCEEDED: Recovery probe confirms effect (or idempotent rerun)
    IN_DOUBT --> ABANDONED: User declines retry on in_doubt prompt
    IN_DOUBT --> AUTHORIZED: User confirms retry on in_doubt prompt
```

### 5.3 End-to-End Request & Tool-Execution Sequence

```mermaid
sequenceDiagram
    autonumber
    participant User as User (Popup / Shortcut / Voice)
    participant Shell as Extension (ChatController)
    participant Svc as RuntimeService + AuthMiddleware
    participant Eng as Engine + Store (SQLite)
    participant Loop as TaskLoop + ActionExecutor
    participant Ctx as Assembler + Streamer
    participant LLM as ProviderFactory -> ModelProvider
    participant Pol as GuardrailEngine (4 Rules)
    participant Cap as Capability (Tools / Sandbox / OS)

    User->>Shell: Type message or speak
    Shell->>Svc: SubmitInput(command_id, text, attachment)
    Svc->>Svc: AuthMiddleware checks INPUT_GATED tier
    Svc->>Eng: submit_input() (idempotent commands table)
    Eng->>Eng: Tx: INSERT user message + ACCEPTED task + events
    Eng-->>Svc: Publish task.accepted + message.completed
    Svc-->>Shell: Event signals -> Projection updates UI
    Eng->>Loop: Schedule TaskLoop.run(task_id)

    loop Until final reply, wait state, or budget cap
        Loop->>Ctx: Assemble prompt + recall memories + privacy filter
        Ctx->>LLM: stream(fresh ModelRequest) via KeyScrubbingProvider
        loop Streamed tokens
            LLM-->>Ctx: TextDelta / ThinkingDelta / ToolCalled
            Ctx-->>Svc: Ephemeral message.delta (coalesced <= 30 Hz) + draft checkpoints
        end
        alt Assistant proposed tool calls
            Loop->>Eng: Tx: Save assistant message + batch + PROPOSED actions
            loop For each action in batch cursor
                Loop->>Pol: GuardrailEngine.decide(subject, grants, taint, provenance)
                alt Decision = allow
                    Loop->>Cap: ActionExecutor.execute() (STARTED -> SUCCEEDED/FAILED + verify)
                    Loop->>Eng: Tx: Save tool observation + advance batch cursor
                else Decision = ask
                    Loop->>Eng: Tx: WAITING_APPROVAL + approval.requested
                    Eng-->>Shell: Show approval card in composer
                    Note over Loop: TaskLoop exits cleanly (no parked coroutine)
                else Decision = deny
                    Loop->>Eng: Tx: POLICY_DENIED + refusal tool observation
                end
            end
        else Model called task.finish
            Loop->>Cap: Run typed checks (file_exists, file_absent, dir_contains, setting_equals, window_present)
            Loop->>Eng: Tx: task.finished (outcome_verified / reported / blocked)
        else Plain assistant reply
            Loop->>Eng: Tx: COMPLETED + save episode summary
        end
    end
```

### 5.4 Crash Recovery & Durability Table (`mei/agent/runner/recovery.py`)

| Persisted State at Startup | Recovery Action | Guarantee |
|---|---|---|
| In-flight `turns` row (`state = 'running'`) | Mark turn `lost`, transition task to `INTERRUPTED` preserving `draft_text`/`draft_thinking` | Never blindly resends an LLM request or duplicates billing |
| `actions` row with `execution = 'STARTED'` | Mark `IN_DOUBT`; idempotent tools re-run safely, non-idempotent tools run `capability.probe()` or create an `in_doubt` user prompt | Never silently repeats a side effect twice |
| `actions` row with `execution = 'AUTHORIZED'` from a prior `epoch` via `once` approval | Reset to require fresh approval | One-time approvals never outlive a runtime crash |
| `pending_deletes` rows left by interrupted conversation deletion or retention | `ConversationJanitor.sweep_pending_deletes()` deletes queued backup/artifact/workspace paths off the event loop before removing rows | Crash-safe disk cleanup without orphaned conversation data |

---

## 6. Guardrails, Security Boundaries & OS Sandboxing

Mei's security model assumes untrusted documents, web pages, clipboard contents, and screen text may contain prompt-injection payloads, and that unrelated local processes on the session bus cannot act with the user's authority.

### 6.1 Chain-of-Responsibility Policy Pipeline (`mei/guardrails/`)

```mermaid
flowchart LR
    Proposal["Tool Proposal\n(Capability + Parsed Params)"]
    Facts["Compute Objective Facts\nEffects, Resources, PathRules,\nProvenance, Task Taint"]
    R1["1. BlocklistRule\nProtected secret stores\n(SSH, GPG, keyrings, browsers)"]
    R2["2. RiskFloorRule\nSensitive files (.env, shell rc),\nstartup/code dirs, destructive,\nalways_ask, untrusted egress"]
    R3["3. GrantRule\nMatching task or standing grant\n+ DisclosureScope match\n(tool_off_machine vs model_content)"]
    R4["4. PresetRule\nCautious | Balanced | Hands off\n+ Taint & Provenance rules"]

    Deny["DENY\n(Hard refusal)"]
    AskOnce["ASK (scope=once)\nNon-overridable floor"]
    Allow["ALLOW\n(Authorized)"]
    Ask["ASK\n(once / task / always)"]

    Proposal --> Facts --> R1
    R1 -->|"denied path"| Deny
    R1 -->|"pass"| R2
    R2 -->|"floor hit"| AskOnce
    R2 -->|"pass"| R3
    R3 -->|"valid grant"| Allow
    R3 -->|"no grant"| R4
    R4 -->|"preset permits"| Allow
    R4 -->|"preset requires user"| Ask
```

**Key security invariants:**
- **Conjunctive, fail-closed disclosure (`DisclosureScope`):** Standing grants separate `tool_off_machine` egress from `model_content` disclosure per cloud `provider_id` (legacy boolean-only grants fail closed for cloud content disclosure).
- **Taint & provenance (`mei/guardrails/provenance.py`):** Reading files, PDFs, clipboard text, window trees, or screen pictures sets `tasks.tainted = 1`. In a tainted task, unconfirmed writes and `memory.save` calls cannot auto-approve; untrusted memories route to `pending_review`.
- **No TOCTOU symlink redirects (`mei/tools/builtin/fs_at.py`):** Policy and execution operate on held directory file descriptors (`O_DIRECTORY`, `O_NOFOLLOW`, `renameat2`). File edits carry the expected file version/stat identity into replacement and preserve conflicting concurrent saves instead of clobbering them.

### 6.2 Multi-Layer OS Containment

```mermaid
flowchart TD
    subgraph FsGuard["Filesystem & Command Containment"]
        DirFd["dir_fd Pinning (fs_at.py)\nO_NOFOLLOW + O_DIRECTORY + version check"]
        Bwrap["bubblewrap Sandbox (tools/sandbox/)\n--ro-bind-fd / --bind-fd approved folders only\nSecret subpaths masked + private /tmp + PID ns"]
        Scope["systemd-run --user --scope\nMemoryMax=2G, CPUQuota=200%, TasksMax=512"]
        Watch["Live inotify SecretWatch (tools/os/watch.py)\nFail-closed on incomplete coverage;\nkills command & withholds output if secret appears"]
    end

    subgraph SecretGuard["Credential & Privacy Containment"]
        DH["KeyringSecretStore (dh_session.py)\nDH-encrypted org.freedesktop.secrets"]
        Origin["ConfiguredOriginGuard\nRe-verifies URL origin AFTER keyring lookup"]
        Scrub["KeyScrubbingProvider + DefaultLogRedactor\nPrefix-aware stream & log secret scrubbing"]
        LocalOnly["Local-Only Privacy Wall (assembler.py)\nLocal-model replies & local_only memories\nexcluded from cloud prompts & cloud TTS"]
    end

    subgraph LockGuard["Fail-Closed Screen Lock & Capture Containment"]
        LockWatch["ScreenSaver Watcher (channels/dbus/screen.py)\nTracks unique owner, fails closed on missing/changing owner"]
        Fanout["Concurrent fanout_lock(ScreenLockTarget)\nSync apply_lock() gate before async worker drain"]
        VoiceLock["VoiceController: suspends PipeWire mic"]
        DeskLock["Desktop: kills worker & blocks observe/act"]
    end

    DirFd --> Bwrap --> Scope
    Bwrap --> Watch
    DH --> Origin --> Scrub --> LocalOnly
    LockWatch --> Fanout
    Fanout --> VoiceLock
    Fanout --> DeskLock
```

---

## 7. Persistence & Data Architecture

All runtime state resides in a single SQLite WAL database (`$XDG_DATA_HOME/mei/mei.db`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`) guarded by a sibling `WriterLock` file (`mei.lock`) so two runtime processes never share a data directory. Every SQL query is encapsulated in `mei/memory/store/` and runs exclusively on the main asyncio thread.

Schema evolution uses 11 strictly forward-only migrations tracked in `meta.schema_version`. Before migrating, the store creates a `VACUUM INTO` backup and retires it only after `PRAGMA quick_check` succeeds.

```mermaid
erDiagram
    conversations ||--o{ messages : "contains"
    conversations ||--o{ tasks : "owns"
    conversations ||--o{ episodes : "summarizes"
    conversations ||--o{ events : "emits"
    conversations ||--o{ memories : "sources"

    tasks ||--o{ turns : "attempts"
    tasks ||--o{ batches : "proposes"
    tasks ||--o{ actions : "executes"
    tasks ||--o{ approvals : "requests"
    tasks ||--o{ grants : "scopes"
    tasks ||--o{ input_requests : "prompts"
    tasks ||--o| episodes : "produces"

    messages ||--o| batches : "triggers"
    batches ||--o{ actions : "groups"
    actions ||--o| approvals : "gated_by"
    actions ||--o| input_requests : "asks"
    approvals ||--o{ grants : "creates"

    conversations {
        text id PK
        text title
        int created_at
        int updated_at
    }
    messages {
        text id PK
        text conversation_id FK
        text task_id FK
        int ordinal
        text role
        text content
        text thinking
        text metadata
        text tool_calls
        text replay
        text action_id
    }
    tasks {
        text id PK
        text conversation_id FK
        text input_message_id
        text state
        text provider
        text mode
        int tainted
        text plan
        text outcome
        int model_calls
        int call_budget
    }
    turns {
        text id PK
        text task_id FK
        int attempt
        text epoch
        text message_id
        text state
        text draft_text
        text draft_thinking
    }
    batches {
        text id PK
        text task_id FK
        text message_id FK
        int seen_ordinal
        int size
        int cursor
    }
    actions {
        text id PK
        text task_id FK
        text batch_id FK
        int position
        text capability
        text params_hash
        text execution
        text verification
        text disposition
        text decision
        text grant_id
        text approval_id
    }
    approvals {
        text id PK
        text task_id FK
        text action_id FK
        text params_hash
        text state
        text scope
        text card
        text decided_by
    }
    grants {
        text id PK
        text task_id FK
        text capability
        text resources
        text approval_id FK
        int discloses
        text disclosure_scope
        int revoked_at
    }
    input_requests {
        text id PK
        text task_id FK
        text action_id FK
        text kind
        text spec
        text state
        text answer
    }
    memories {
        text id PK
        text kind
        text text
        text provenance
        text status
        text sensitivity
        int pinned
        text superseded_by
        int use_count
    }
    episodes {
        text task_id PK
        text conversation_id FK
        text summary
        int created_at
    }
    events {
        int seq PK
        text event_id UK
        text conversation_id
        text task_id
        text type
        int required
        text epoch
        text payload
    }
    commands {
        text command_id PK
        text method
        text request_hash
        text result
        int created_at
    }
    config {
        int id PK
        int revision
        text document
    }
    meta {
        text key PK
        text value
    }
    imports {
        text source PK
        text sha256 PK
        int imported_at
        text counts
    }
    pending_deletes {
        int id PK
        text path UK
        int created_at
    }
```

**Full-Text Search (FTS5):** Three trigger-maintained contentless `unicode61` virtual tables (`content='', contentless_delete=1`) index `messages_fts(content)`, `memories_fts(text)`, and `episodes_fts(summary)` transactionally alongside base writes. `Store.reindex()` rebuilds all three cleanly without running raw `VACUUM` against contentless rowid indexes.

**On-disk directories:**
- `$XDG_DATA_HOME/mei/mei.db` (+ `mei.lock`): canonical SQLite WAL database
- `$XDG_DATA_HOME/mei/backups/<conversation_id>/`: pre-overwrite file backups (capped at 16 MiB per file)
- `$XDG_DATA_HOME/mei/artifacts/<conversation_id>/`: spilled long command output (capped at 20 MiB per command)
- `$XDG_CACHE_HOME/mei/workspaces/<conversation_id>/`: per-conversation sandbox scratch folders
- `$XDG_RUNTIME_DIR/mei/pages/`: rendered PDF page PNGs (ephemeral, gone at logout)

---

## 8. Capabilities, LLM Providers & Context Assembly

### 8.1 Built-in Capability Catalog (34 Tools)

Every tool is registered in [catalog.py](../../runtime/src/mei/tools/builtin/catalog.py) and translated on the wire by replacing `.` with `_` (for OpenAI/Anthropic tool-name rules):

| Group | Capabilities | Notable Mechanics |
|---|---|---|
| **Filesystem (8)** | `fs.list`, `fs.read_text`, `fs.search`, `fs.write_text`, `fs.edit`, `fs.make_dir`, `fs.move`, `fs.trash` | `dir_fd` TOCTOU pinning (`fs_at.py`), version-checked edits, off-loop backups, PDF text extraction via jailed `pdftotext` |
| **Shell & Sandbox (3)** | `shell.run`, `shell.run_host`, `shell.output` | `shell.run` uses `bubblewrap` + `inotify` watch; `shell.run_host` has `always_ask = True`; 610 s timeout; spill file reading via `shell.output` |
| **Desktop & OS (8)** | `apps.list`, `apps.launch`, `windows.list`, `windows.focus`, `clipboard.read`, `clipboard.write`, `notify.send`, `system.status` | Uses reverse `ShellBridge` for windows/apps/clipboard and `BusNotifier` for desktop alerts |
| **Settings, Media & Sound (6)** | `settings.get`, `settings.set`, `media.status`, `media.control`, `sound.get_volume`, `sound.set_volume` | Strict allowlist of 13 GNOME GSettings keys; MPRIS D-Bus control; PipeWire `wpctl` volume |
| **Memory & History (4)** | `memory.save` *(meta)*, `memory.search`, `memory.forget`, `history.search` | FTS5 search across active memories, episodes, and past chats; `local_only` redaction |
| **Computer Use (2)** | `desktop.observe`, `desktop.act` | Jailed `/usr/bin/python3` AT-SPI + ScreenCast/RemoteDesktop worker (45 s timeout) |
| **Meta & Verification (3)** | `plan.update` *(meta)*, `ask_user` *(meta)*, `task.finish` *(meta)* | Loop-handled orchestration; `task.finish` runs the 5 typed checks (`file_exists`, `file_absent`, `dir_contains`, `setting_equals`, `window_present`) |

### 8.2 Provider Pipeline & Context Assembly (`mei/models/` + `mei/agent/context/`)

Mei ships **13 selectable provider profiles** (`ollama`, `llamacpp`, `lmstudio`, `openai`, `anthropic`, `gemini`, `groq`, `mistral`, `openrouter`, `deepseek`, `fireworks`, `nvidia`, `custom`) plus **2 retired non-selectable profiles** (`opencode`, `githubcopilot`, retained only so older stored configs decode with a clear message) and a test-gated `fake` provider (`MEI_ALLOW_FAKE_PROVIDER=1`).

```mermaid
flowchart LR
    Hist["Conversation History +\nRecalled Memories +\nTool Observations"]
    Privacy["Privacy Filter (assembler.py)\nExclude local_only memories &\nlocal-model text from cloud;\nenforce cloud_files policy"]
    Budget["Context Budgeter\nCloud: 400k chars\nLocal: 64k chars\nKeep newest 3 observations whole"]
    Factory["ProviderFactory\nResolve profile + URL validation +\nKeyring lookup + Origin re-check"]
    Transport["HTTP Transport Selection\nCloud: proxy-aware client\nLoopback: direct client (preserves TLS)"]
    Adapter["Wire Adapter\nOpenAIChat | Anthropic |\nGemini | Ollama"]
    Scrub["KeyScrubbingProvider\nPrefix-aware stream & error\ncredential redaction"]
    Stream["Streamer\n30 Hz delta coalesce +\n2s / 2KB draft checkpoints +\nPre-stream retry / compat fallback"]

    Hist --> Privacy --> Budget --> Factory --> Transport --> Adapter --> Scrub --> Stream
    Stream -.->|"Pre-stream transient error or\nCompatibilityFallback (rebuilds fresh)"| Privacy
```

---

## 9. Live Voice Subsystem (`mei/channels/voice/`)

Voice is organized into a clean nested package (`audio/`, `models/`, `text/`, `worker/`) coordinated by `VoiceController` and pure `VoiceSessionState`. Audio never leaves memory, the worker jail has no network or home directory access, and the microphone suspends immediately on screen lock or when another desktop app starts recording.

### 9.1 Audio Processing & Synthesis Pipeline

```mermaid
flowchart LR
    subgraph Worker["Jailed Voice Worker (bubblewrap, no net, no home)"]
        Mic["PipeWire Capture\n(16 kHz mono float32;\noptional PipeWire AEC)"]
        Denoise["GTCRN Denoiser"]
        VAD["Silero VAD"]
        KWS["KWS Wake Word\n('Hey Mei')"]
        STT["Streaming Kroko STT\n(or Cloud STT proxy)"]
        Turn["WordTurn Adaptive\nEnd-of-Turn Detector"]
        TTS["Piper / Kokoro CPU TTS\n(or Cloud TTS proxy)"]
        GPU["On-Demand GpuKokoro\n(CUDA child, idle sleep)"]
        Sink["PipeWire Playback\n(25 ms loudness -> Live bar)"]
    end

    subgraph Core["mei-runtime (VoiceController)"]
        Clean["Cleanup Chain\n(Rules + Boost Words)"]
        State["VoiceSessionState\n(Session, Lock, Owner, Attachment)"]
        Engine["Agent Engine\n(SubmitInput / ResolveApproval / Cancel)"]
        Replies["Replies Sentence Splitter\n+ Local-Only TTS Guard"]
        Cloud["CloudSpeech\n(OpenAI / Groq / Gemini\nwith local fallback)"]
    end

    Mic --> Denoise --> VAD
    VAD --> KWS
    VAD --> STT --> Turn
    Turn -->|"Partial / Final JSON"| Clean --> State --> Engine
    Engine -->|"Streaming deltas"| Replies
    Replies -->|"Sentences + local_only flag"| TTS
    Replies -.->|"Cloud TTS (if enabled & not local_only)"| Cloud
    Cloud -.->|"Fallback on failure"| TTS
    TTS <-->|"Wake / synthesize"| GPU
    TTS --> Sink
```

### 9.2 Live Conversation, Barge-In & Contention Sequence

```mermaid
sequenceDiagram
    autonumber
    participant Shell as Extension (VoicePresenter + VoiceBar)
    participant VC as VoiceController + VoiceSessionState
    participant PW as PipeWire MicUsers Watcher
    participant Worker as Jailed Voice Worker
    participant Eng as Agent Engine

    Shell->>VC: VoiceListen(conversation_id, dictate, by, owner)
    VC->>VC: Bind session & conversation scope (VOI-101)
    VC->>Worker: Listen(no_speech_s, barge_in, echo_cancel)
    Worker-->>VC: Partial(text) + MicLevel(levels)
    VC-->>Shell: Ephemeral voice.partial + voice.level
    Worker-->>VC: Final(utterance)
    VC->>VC: Run cleanup chain (rules + boost words)
    alt Spoken "stop" / "cancel that"
        VC->>Eng: Cancel running task
    else Spoken "yes, do it" on eligible read-back approval
        VC->>Eng: ResolveApproval(scope="once", decided_by="voice")
    else Normal utterance
        VC->>Eng: SubmitInput(source="voice", bound conversation_id, scoped attachment)
        Eng-->>VC: Streaming message.delta -> sentence chunks
        VC->>Worker: Say(sentence, local_only)
        Worker-->>VC: Speaking + PlaybackLevel -> voice.level
    end
    alt User interrupts (earphones or PipeWire AEC)
        Worker-->>VC: BargeIn -> stop playback immediately & resume listening
    else Another app opens microphone
        PW-->>VC: Recording detected -> Suspend worker & show paused note
    else Screen locks or owning Shell detaches
        VC->>VC: apply_lock(True) / on_client_detached() -> Suspend / Hush immediately
    end
```

---

## 10. Computer-Use Subsystem (`mei/tools/computer/`)

Computer use prioritizes structured accessibility (**AT-SPI**) first and falls back to **ScreenCast** frames + **RemoteDesktop** pointer/keyboard input only when needed (ADRs 0022–0023, 0036, 0044). The jailed worker runs under `/usr/bin/python3` with system PyGObject only (zero third-party Python packages), behind `xdg-dbus-proxy` permitting only the accessibility bus, the Desktop Portal, and the Shell's `ControlRevoked` signal.

```mermaid
sequenceDiagram
    autonumber
    participant Model as Agent Loop (desktop.observe / desktop.act)
    participant Desk as Desktop Controller (mei/tools/computer)
    participant Bridge as ShellBridge + ComputerControl
    participant Worker as Jailed /usr/bin/python3 Worker
    participant Apps as Target App (AT-SPI & XDG Portal)

    Model->>Desk: observe(window, picture) or act(action)
    Desk->>Bridge: GetIdleTime() -> check user not moving mouse/keys
    alt User active within 1500 ms
        Desk-->>Model: busy -> task enters WAITING_RESOURCE
    else Idle
        Desk->>Bridge: ShowOverlay(true) -> display top-bar chip
        Desk->>Bridge: MakeWay(window_id) -> close popup & focus target window
        Desk->>Worker: Renewing Control Lease (every 250 ms, valid 600 ms)
        Desk->>Worker: Observe / Act JSON-line request
        Worker->>Apps: Inspect AT-SPI tree / capture ScreenCast frame / send Portal input
        alt Focused widget is a password field
            Worker-->>Desk: ActError("handoff")
            Desk-->>Model: Scrub proposed value -> WAITING_INPUT password handoff card
        else Action succeeded
            Worker-->>Desk: Snapshot / ActResult
            Desk-->>Model: ActionResult (+ bounded picture path for vision models)
        end
    end

    rect rgb(245, 225, 225)
        Note over Bridge,Worker: Emergency Kill Switch (Super+Alt+Escape or top-bar chip)
        Bridge-->>Worker: Direct broadcast ControlRevoked (bypasses runtime via bus filter)
        Bridge->>Desk: D-Bus KillSwitch(reason) (public, awaits nothing)
        Worker->>Worker: Drop lease & exit immediately (< 50 ms)
    end
```

---

## 11. Operational Limits, Packaging & Verification Matrix

### 11.1 Centralized Operational Limits

| Domain | Namespace | Key Bounds |
|---|---|---|
| **Context Assembly** | `ContextLimits` | `BUDGET_CHARS`: `400,000` (cloud) / `64,000` (local); `MAX_OBSERVATION_CHARS = 50,000`; `KEEP_WHOLE = 3`; `SHORTENED_CHARS = 2,000` |
| **Streaming & HTTP** | `StreamLimits` | `DELTA_COALESCE_S = 0.033s` (~30 Hz); draft checkpoint every `2s` / `2,048` chars; `CALL_TIMEOUT_S = 600s`; `MAX_ATTEMPTS = 3`; `MAX_RESPONSE_BYTES = 8 MiB`; `MIN_API_KEY_LENGTH = 8` |
| **SQLite Journals** | `JournalLimits` | `MAX_EVENTS = 20,000`; `MAX_COMMANDS = 5,000`; `MAX_REPLAY_EVENTS = 5,000`; `RETENTION_EVERY_S = 3,600s` |
| **Files & Backups** | `FileLimits` | `MAX_READ_CHARS = 100,000`; `MAX_WRITE_CHARS = 1,000,000`; `MAX_BACKUP_BYTES = 16 MiB`; `BACKUP_CHUNK_BYTES = 64 KiB` |
| **Agent Loop** | `TaskLimits` | `MORE_CALLS = 25`; `MORE_TIME_MS = 30 min`; `REPEAT_LIMIT = 2`; `MAX_REASON_CHARS = 400` |
| **PDF & Sandbox** | `SandboxLimits` / `runner.py` | Command scope: `MemoryMax=2G`, `CPUQuota=200%`, `TasksMax=512`, `SPILL_MAX=20 MiB`; PDF scope: `512M`, `100%`, `64` tasks, `30s` |
| **Computer Use** | `ComputerLimits` | `LEASE_EVERY_S = 0.25s`; `LEASE_VALID_MS = 600ms`; `USE_IDLE_S = 30s`; `ACTIVE_MS = 1,500ms`; `OWN_INPUT_MARGIN_MS = 300ms` |
| **Extension UI** | `ViewerLimits`, `AttachmentLimits`, `TimelineLimits`, `UiTimings` | Text viewer `256 KiB`; image `8192 px` / `25 MP` / zoom `4096 px`; attachment `8,000` chars / `20` files; timeline window `60` items; D-Bus call timeout `10s` |

### 11.2 Release Packaging & User-Scoped Installer Lifecycle

```mermaid
flowchart LR
    Build["scripts/build-release.sh"]
    ExtBuild["npm run build +\nscripts/check-bundle.js\n(unminified dist/ + LICENSE)"]
    Wheel["uv build --wheel\nmei_runtime-*.whl\n(bundles dist/ + LICENSE)"]
    Lock["uv export --frozen\nconstraints.txt"]
    Pin["Pinned release/install.sh\n(SHA256 for wheel,\nconstraints & uv binaries)"]
    Install["install.sh (user-only, no sudo)\nPreflight: GNOME 50, FTS5,\ngsettings/gdbus/dconf"]
    StopOld["Stop existing runtime\n(systemd + D-Bus owner PID)\nbefore tool upgrade/uninstall"]
    Tool["uv tool install --constraints\n+ install systemd/D-Bus units\n+ copy extension & enable"]

    Build --> ExtBuild --> Wheel --> Pin
    Build --> Lock --> Pin
    Pin --> Install --> StopOld --> Tool
```

### 11.3 Automated Verification Matrix

| Layer / Scope | Command | What It Proves |
|---|---|---|
| **Shell Scripts** | `for f in install.sh scripts/*.sh scripts/lib/*.sh; do bash -n "$f"; done` | Bash syntax across installer, release, E2E, and install-test scripts (plus `shellcheck -S error` in CI) |
| **Worker Boundary** | `PYTHONPATH=runtime/src /usr/bin/python3 -c "import mei.tools.computer.worker"` | Computer-use worker imports cleanly under system Python with zero third-party deps |
| **Extension & Contracts** | `npm run check` | Unit + 4-layer architecture tests (`tests/`), `tsc --noEmit`, formatting, prod build, UI-only `check-bundle.js` |
| **Runtime Lint & Types** | `npm run lint:runtime` | `ruff` (`E,F,W,B,BLE,ASYNC,PLE,PLW,S,SIM,UP,RUF,C901`) and `pyright` (0 errors) |
| **Runtime Architecture Guards** | `cd runtime && uv run pytest tests/unit/test_architecture.py` | Acyclic 8-pillar DAG, SQL encapsulation, TS↔Python parity, doc link & IPC/schema freshness, docstring & shadowing guards |
| **Runtime Deterministic Suite** | `cd runtime && env -u GSETTINGS_SCHEMA_DIR -u XDG_RUNTIME_DIR dbus-run-session -- uv run pytest -m "not voice_models"` | Full unit, integration, security, durability, process D-Bus, and deterministic voice suites |
| **Runtime Live Voice Models** | `cd runtime && env -u GSETTINGS_SCHEMA_DIR -u XDG_RUNTIME_DIR dbus-run-session -- uv run pytest -m "voice_models"` | Live local `sherpa-onnx` STT/TTS/VAD/KWS and private PipeWire AEC barge-in tests |
| **Agent Evals** | `env -u GSETTINGS_SCHEMA_DIR npm run eval` | 28 world-scored end-to-end tasks across easy → extremely hard tiers |
| **Install Lifecycle** | `scripts/install-test.sh` | Private-home wheel build, install, D-Bus activation, spaced-path upgrade, safe stop-before-remove, locked-DB purge guard, uninstall, purge |
| **Nested GNOME Shell E2E** | `scripts/e2e-stage1.sh` & `scripts/e2e-computer.sh` | Real headless GNOME Shell 50+ acceptance across setup, chat, approvals, large page, PDFs, voice, dictation, AT-SPI, portals, and kill switch |
