# IPC Protocol Reference

Session D-Bus contract between the GNOME Shell extension (`src/domain/contracts/`, `src/client/dbus/`) and the Python runtime (`runtime/src/mei/protocol.py`, `runtime/src/mei/channels/dbus/`).

- **Bus name:** `com.andystmc.Mei1`
- **Object path:** `/com/andystmc/Mei1`
- **Interface:** `com.andystmc.Mei1.Runtime`
- **Error prefix:** `com.andystmc.Mei1.Error.` (`InvalidArgument`, `NotFound`, `Conflict`, `Busy`, `Unsupported`, `AccessDenied`, `Unavailable`, `Internal`)
- **Protocol version:** `[2, 5]` (major version `2` must match on `Hello`)
- **Wire encoding:** Every method takes one JSON string `(s)` and returns one JSON string `(s)`. Events are delivered as unicast `Event(s)` D-Bus signals to attached clients.

## Methods (45)

Auth tiers correspond directly to `AuthTier` in `runtime/src/mei/channels/dbus/handlers/base.py`:
- `public`: Any local session-bus peer.
- `shell_only`: Verified GNOME Shell extension process only.
- `input_gated`: Verified Shell by default, or external peers when `clients.external_input` is enabled.
- `conditional`: Caller check depends on payload semantics.

### Chat, Tasks & Grants (`mei/channels/dbus/handlers/chat.py`)

| Method | Auth Tier | Sync/Async | Purpose |
|---|---|---|---|
| `Hello` | `public` | async | Negotiate protocol major version, register client kind, and optionally verify/attach `ShellBridge`. |
| `Attach` | `public` | sync | Subscribe to events (`all` or one conversation) and atomically return replay events or a snapshot + active streams. |
| `Detach` | `public` | sync | Unsubscribe caller from `Event` signals. |
| `GetConversation` | `public` | sync | Fetch full snapshot (messages, tasks, actions, approvals, input requests, memories, streams) for one conversation. |
| `SubmitInput` | `input_gated` | async | Create a user message (with optional attachment) and start an agent task (`command_id` idempotent). |
| `Cancel` | `public` | sync | Request cancellation of a running or waiting task (`command_id` idempotent). |
| `Resume` | `input_gated` | async | Resume an `INTERRUPTED` or paused task (`command_id` idempotent). |
| `Pause` | `public` | sync | Hold a running task before its next action (`command_id` idempotent). |
| `DeleteConversation` | `shell_only` | async | Delete a conversation, its SQLite cascade rows, scratch workspace, and artifacts (`command_id` idempotent). |
| `ResolveApproval` | `shell_only` | async | Allow (with scope `once`, `task`, or `always`) or deny a pending approval card (`command_id` idempotent). |
| `AnswerInput` | `shell_only` | async | Answer a pending `question`, `continue`, `in_doubt`, or `handoff` input request (`command_id` idempotent). |
| `ListGrants` | `public` | sync | List active persistent (`always`) capability grants. |
| `RevokeGrant` | `public` | sync | Revoke a persistent grant by `grant_id` (`command_id` idempotent). |
| `Ping` | `public` | sync | Lightweight health probe returning current durable `seq` (`COMPAT`). |

### Config, Providers, Setup & Logs (`mei/channels/dbus/handlers/config.py`)

| Method | Auth Tier | Sync/Async | Purpose |
|---|---|---|---|
| `GetConfig` | `public` | sync | Return current `Config` document and compare-and-set `revision`. |
| `UpdateConfig` | `conditional` | async | Compare-and-set config update (`shell_only` required to flip `clients.external_input` from `false` to `true`). |
| `ListProviders` | `public` | sync | Return provider catalog metadata (labels, auth types, default URLs, fallback models, selectability). |
| `ListModels` | `public` | async | Query live model list for a provider (falling back to static suggestions when unconfigured). |
| `SetupStatus` | `public` | async | Return setup assistant status across service, keyring, models, approvals, memory, voice, computer, and privacy steps. |
| `SetupApply` | `public` | async | Persist setup step choices or skip/completion state. |
| `TestProvider` | `public` | async | Send a short probe request to verify provider connectivity and credentials. |
| `GetLogs` | `public` | sync | Fetch redacted recent runtime log entries after a cursor `id`. |
| `ClearLogs` | `public` | sync | Clear the in-memory `RecentLogs` ring buffer. |

### Memory (`mei/channels/dbus/handlers/memory.py`)

| Method | Auth Tier | Sync/Async | Purpose |
|---|---|---|---|
| `Memories` | `public` | sync | Search and paginate stored memories (`query`, `status`, `limit`, `offset`) plus pending-review count. |
| `UpdateMemory` | `conditional` | async | Edit text, status, pin, or sensitivity (`command_id` idempotent; non-Shell activations/rewrites emit a visible desktop notification per ADR 0012). |
| `ForgetMemory` | `public` | sync | Delete one memory by `memory_id` or purge all memories (`everything: true`, `command_id` idempotent). |

### Voice (`mei/channels/dbus/handlers/voice.py`)

| Method | Auth Tier | Sync/Async | Purpose |
|---|---|---|---|
| `VoiceListen` | `shell_only` | async | Start Live conversation or one-shot dictation (`dictate`, `by`). |
| `VoiceStop` | `shell_only` | async | Stop listening, speaking, or reading aloud. |
| `VoiceStatus` | `public` | sync | Return current voice controller state, note, dictation flag, and `reading_message_id`. |
| `VoiceModels` | `public` | async | Return local model inventory, download state, available voices, GPU availability, and boost words. |
| `VoiceDownload` | `public` | sync | Start pinned-checksum download for requested voice model IDs. |
| `VoiceCheckMic` | `public` | async | Sample microphone level (`db`, `peak_db`, `clipped_pct`, `overdriven`) without exposing audio. |
| `VoiceFixMic` | `public` | async | Lower overdriven microphone source gain via PipeWire/wpctl. |
| `VoiceTestSpeaker` | `public` | async | Play a short spoken test phrase on the configured output device. |
| `VoiceDevices` | `public` | async | List available PipeWire microphone and output devices. |
| `VoiceRemove` | `public` | async | Remove downloaded voice model files by ID. |
| `VoiceAttach` | `shell_only` | async | Stage a dropped/selected attachment for the next spoken voice turn. |
| `VoiceReadAloud` | `shell_only` | async | Speak a reply's text aloud (`message_id`, `text`). |
| `VoiceStopReading` | `shell_only` | async | Stop active read-aloud playback without cancelling unrelated voice state. |

### Computer Use & Viewers (`mei/channels/dbus/handlers/computer.py`)

| Method | Auth Tier | Sync/Async | Purpose |
|---|---|---|---|
| `KillSwitch` | `public` | async | Immediately kill the computer-use worker and stop active desktop control (no caller check). |
| `ComputerStatus` | `public` | async | Check bubblewrap availability, GNOME toolkit accessibility setting, and ScreenCast portal permission. |
| `ComputerAllowScreen` | `public` | async | Trigger GNOME's native ScreenCast/RemoteDesktop portal consent dialog. |
| `LatestPicture` | `shell_only` | async | Return metadata and path for the newest captured screen PNG of a conversation/task. |
| `PdfInfo` | `shell_only` | async | Return page count of an absolute normalized PDF path via jailed `pdfinfo`. |
| `PdfPage` | `shell_only` | async | Render one PDF page to a temporary PNG via jailed `pdftoppm` and return path and dimensions. |

## Events (30)

Every event is wrapped in an `Envelope`:
`{ v, type, event_id, epoch, at, required, seq, conversation_id, task_id, payload }`.
On the TypeScript side, `Envelope` in [protocol.ts](../../src/domain/contracts/protocol.ts) is a discriminated union over all 30 event types (`EventPayloadMap`), verified against Python by [test_architecture.py](../../runtime/tests/unit/test_architecture.py).

### Durable Events (24 — persisted in `events`, monotonic `seq`)

| Event | Payload Fields |
|---|---|
| `conversation.created` | `{ conversation }` |
| `conversation.deleted` | `{ conversation_id }` |
| `message.completed` | `{ message }` |
| `task.accepted` | `{ task }` |
| `task.state_changed` | `{ task_id, from, to, error }` |
| `model.started` | `{ task_id, turn_id, attempt, message_id }` |
| `task.finished` | `{ task_id, state, error, draft?, outcome? }` |
| `config.changed` | `{ revision }` |
| `plan.updated` | `{ task_id, plan }` |
| `action.proposed` | `{ action }` |
| `policy.decided` | `{ action }` |
| `action.started` | `{ action }` |
| `action.updated` | `{ action }` |
| `action.finished` | `{ action }` |
| `approval.requested` | `{ approval }` |
| `approval.resolved` | `{ approval_id, action_id, state, scope }` |
| `input.requested` | `{ request }` |
| `input.answered` | `{ request_id, state }` |
| `grant.created` | `{ grant }` |
| `grant.revoked` | `{ grant_id }` |
| `memory.saved` | `{ memory }` |
| `memory.pending_review` | `{ memory }` |
| `memory.updated` | `{ memory }` |
| `memory.deleted` | `{ memory_id }` |

### Ephemeral Events (6 — `seq: null`, best-effort live signals)

| Event | Payload Fields |
|---|---|
| `message.delta` | `{ message_id, chunk, text, thinking }` |
| `runtime.notice` | `{ level?, message?, ... }` |
| `voice.state` | `{ state, note, conversation_id, dictating? }` |
| `voice.partial` | `{ text, raw?, final, dictation? }` |
| `voice.reading` | `{ message_id, reading }` |
| `voice.level` | `{ source, levels, step_ms }` |

## Reverse ShellBridge Interface (`src/shell/bridge.ts`)

Exported on the GNOME Shell extension's own session-bus connection and announced to the runtime during `Hello` (verified against `org.gnome.Shell`). Only the unique bus name currently owning `com.andystmc.Mei1` may call these methods; all other senders receive `org.freedesktop.DBus.Error.AccessDenied`.

- **Object path:** `/com/andystmc/Mei1/ShellBridge`
- **Interface:** `com.andystmc.Mei1.ShellBridge`
- **Wire encoding:** One JSON string `(s)` in, one JSON string `(s)` out.

| Method | Purpose |
|---|---|
| `ListWindows` | Return open normal windows (`id`, `app_id`, `title`, `focused`, `pid`, stage `buffer`/`frame` rects, `monitor`). |
| `LaunchApp` | Activate a `.desktop` application or launch it with validated `file://` URIs. |
| `FocusWindow` | Activate a normal window by compositor window ID. |
| `ClipboardGet` | Read current clipboard text (bounded to `20,000` chars). |
| `ClipboardSet` | Write text to the clipboard (bounded to `20,000` chars). |
| `GetIdleTime` | Return compositor idle duration in milliseconds (`ms`) for user-activity yield checks. |
| `GetMonitors` | Return monitor geometry rects and scale factors for multi-monitor coordinate mapping. |
| `ShowOverlay` | Show or hide the top-bar "Using the computer" chip (`active: boolean`). |
| `MakeWay` | Close Mei's popup so its grab never intercepts synthetic input, and optionally focus `window_id`. |

## Direct Shell Kill-Switch Signal (`src/shell/panel/computerChip.ts`)

When the user triggers `Super+Alt+Escape` or clicks the top-bar computer-use chip, the extension broadcasts a session-bus signal directly to the jailed computer-use worker (allowed through the worker's `xdg-dbus-proxy` filter, bypassing the runtime in case it is frozen) in parallel with calling `KillSwitch` on the runtime:

- **Object path:** `/com/andystmc/Mei1/Control`
- **Interface:** `com.andystmc.Mei1.Control`
- **Signal:** `ControlRevoked(s reason)` — accepted by the worker only when emitted by the verified `org.gnome.Shell` unique bus name.

See [Comprehensive System Architecture](../architecture/architecture.md#4-inter-process-communication--wire-protocols) for sequence diagrams of `Hello`/`Attach`, event replay, `ShellBridge`, and worker protocols.
