# Request Lifecycle

How a single user request moves through Mei from input to durable completion, streaming, approvals, and crash recovery.

## End-to-End Flow

```
User (popup / shortcut / voice)
  │
  ▼
src/shell/presenters/controller.ts ──► src/client/dbus/client.ts (D-Bus SubmitInput)
                                │
                                ▼
                  mei/channels/dbus/auth.py + handlers/chat.py (AuthMiddleware check)
                                │
                                ▼
                  mei/agent/engine.py (SQLite Tx: user message + ACCEPTED task)
                                │
                                ▼
                  mei/agent/runner/loop.py + executor.py (TaskLoop.run, bound to log contextvars)
                    ├── mei/agent/context/assembler.py  build prompt, recall memories, apply privacy filter
                    ├── mei/agent/context/streaming.py  stream deltas (ephemeral message.delta) + save drafts
                    ├── mei/agent/context/decide.py     propose actions → mei/guardrails/engine.py
                    │     ├── allow ─► ActionExecutor.execute ─► store tool observation
                    │     ├── ask   ─► WAITING_APPROVAL ─► approval.requested ─► popup card
                    │     └── deny  ─► POLICY_DENIED ─► store refusal observation
                    └── mei/agent/runner/finish.py      run typed acceptance checks ─► task.finished
                                │
                                ▼
                  mei/channels/dbus/service.py (unicast Event signals to attached clients)
                                │
                                ▼
                  src/domain/state/projection.ts ──► src/domain/state/timeline.ts ──► src/shell/views/popup/chatPopup.ts
```

## Key Invariants

1. **Idempotent command intake:** `SubmitInput`, `Cancel`, `Resume`, `Pause`, `ResolveApproval`, `AnswerInput`, `DeleteConversation`, `RevokeGrant`, `UpdateMemory`, and `ForgetMemory` carry a client-generated `command_id` recorded in the `commands` table with a hash of the request payload. Retries return the stored reply without duplicating work.
2. **Atomic snapshot & replay:** `Attach` runs synchronously on the single-threaded asyncio loop. The client is registered, `seq` is read, and either a snapshot or all surviving durable events after `after_seq` (up to `MAX_REPLAY_EVENTS = 5000`) are queued before any newer `Event` signal can be emitted.
3. **Durable action ledger:** Assistant tool calls create a `batches` row and `PROPOSED` rows in `actions` in the same SQLite transaction as the assistant message. Each action advances through `mei/domain/states.py` (`PROPOSED → AUTHORIZED → STARTED → SUCCEEDED/FAILED/CANCELLED/IN_DOUBT`) and writes exactly one tool-result message when terminal, advancing the batch cursor.
4. **Waiting is stored state, not a live coroutine:** When an action requires approval (`WAITING_APPROVAL`), asks the user (`WAITING_INPUT`), or waits for another task (`WAITING_RESOURCE`), `TaskLoop.run()` exits cleanly. `ResolveApproval`, `AnswerInput`, or `Resume` moves the task back to `RUNNING` and schedules a fresh loop run from the persisted batch cursor.
5. **Startup reconciliation (`mei/agent/runner/recovery.py`):** On restart, in-flight model turns become `INTERRUPTED` with their saved draft (never blindly re-sent); `STARTED` actions without results become `IN_DOUBT` (re-run only if idempotent, else probed, else asked); one-time `AUTHORIZED` actions re-ask for approval so single-use cards never outlive a process crash.
6. **Honest verification (`mei/agent/runner/finish.py`):** When the model calls `task_finish`, Mei runs typed criteria checks (`file_exists`, `file_absent`, `dir_contains`, `setting_equals`, `window_present`) directly against the system. Criteria without a typed check stay `reported`; a task earns `outcome_verified` only when every criterion has a passing check.
7. **Structured correlation:** `TaskLoop` binds `conversation_id`, `task_id`, and `turn_id` via `contextvars` (`mei/ops/logging.py`), attaching them to every JSON log line emitted during that turn.

## Live Voice Flow (Barge-In & Cloud Fallback)

```
Shortcut / Live button / Wake word
  │
  ▼
src/shell/presenters/voicePresenter.ts ──► D-Bus VoiceListen (shell_only) ──► mei/channels/voice/controller.py
                                                                   │
                                 ┌─────────────────────────────────┴────────────────────────────────┐
                                 ▼ (JSON lines over stdin/stdout, mei/channels/voice/wire.py)       │
              Jailed voice worker (mei/channels/voice/jail.py → mei/channels/voice/worker/main.py)  │
                ├── PipeWire capture + VAD + streaming Kroko STT (or cloud STT proxy)               │
                ├── Emits Partial/Final/Loudness ─► ephemeral voice.partial / voice.level           │
                └── On end-pause ─► Engine.submit_input(source="voice")                             │
                                                                                                    ▼
              Streaming reply (mei/channels/voice/text/replies.py) ─► sentence chunks ─► Piper/Kokoro (or cloud TTS)
                ├── Cloud STT/TTS failure ─► automatic fallback to local Kroko/Piper (mei/channels/voice/cloud.py)
                ├── Local-model / local-only-memory / sensitive-read replies ─► forced local TTS (ADR 0042)
                ├── Barge-in (earphones or PipeWire AEC) ─► BargeIn cancels TTS & resumes listening
                └── Screen lock / another app recording ─► suspends mic capture until cleared
```

- Spoken confirmations (`"yes, do it"`) can approve only small, undoable, private actions that Mei just read aloud (ADR 0018); all other approvals require clicking the card in the popup.

## Computer Use Flow (`MakeWay` & Direct Shell Kill Switch)

```
Model calls desktop_observe / desktop_act (mei/tools/builtin/computer.py)
  │
  ▼
mei/guardrails/engine.py (approval / screen_ok check) ──► mei/tools/computer/controller.py
  ├── ShellBridge.ShowOverlay(true) ─► top-bar chip (src/shell/panel/computerChip.ts)
  ├── ShellBridge.MakeWay()         ─► closes Mei's popup so it never blocks target windows
  └── Renewing short input lease ───► Jailed /usr/bin/python3 worker (mei/tools/computer/jail.py)
                                        ├── AT-SPI tree inspection & semantic actions (tree.py, act.py)
                                        ├── ScreenCast / RemoteDesktop portal frames & input (portal.py)
                                        ├── Password focus ─► ActError("handoff") ─► WAITING_INPUT card
                                        └── Person moves pointer/keys ─► pauses automatically

Kill switch (Super+Alt+Escape or top-bar chip):
  src/shell/panel/computerChip.ts (ComputerControl.stop)
    ├── Hides top-bar chip immediately
    ├── Broadcasts com.andystmc.Mei1.Control.ControlRevoked on session bus (passes worker bus filter directly)
    └── Calls D-Bus KillSwitch (public, awaits nothing first) on mei-runtime
    └── Worker drops lease & exits immediately even if the runtime loop is blocked or dead.
```

See [Comprehensive System Architecture](architecture.md) for full state diagrams and sequence flows across every subsystem.
