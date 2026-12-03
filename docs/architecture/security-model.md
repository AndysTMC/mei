# Security Model

Mei's security boundaries assume the LLM can be steered by untrusted files, web pages, screen text, or clipboard content, and that other local processes on the same session bus are not automatically trusted to act with the user's authority.

## 1. Process Isolation & UI-Only Extension

- **Extension (`src/`):** UI-only GNOME Shell extension (ADR 0002). Verified on every build by [check-bundle.js](../../scripts/check-bundle.js): `dist/` contains no HTTP client (`gi://Soup`), no filesystem writes, no provider transport URLs, no dev hooks in production builds, and no synchronous main-loop I/O in `dist/extension.js`.
- **Runtime (`runtime/src/mei/`):** Unprivileged systemd user service owning SQLite storage, provider HTTP calls, policy evaluation, and tool execution.

## 2. D-Bus Caller Authentication (`mei/channels/dbus/auth.py`, `peers.py`, `handlers/`)

Every D-Bus method carries an explicit `AuthTier` in `RuntimeService.routes`, enforced centrally at registration/dispatch by `AuthMiddleware` (`mei/channels/dbus/auth.py`) for `shell_only` and `input_gated` tiers:

- `shell_only`: Verified in `mei/channels/dbus/peers.py` by matching the caller against `GetNameOwner("org.gnome.Shell")` and checking `GetConnectionUnixProcessID` resolves `/proc/<pid>/exe` to a non-user-writable binary named `gnome-shell`. Protects approvals (`ResolveApproval`), answering questions (`AnswerInput`), deleting conversations (`DeleteConversation`), microphone/voice control (`VoiceListen`, `VoiceStop`, `VoiceAttach`, `VoiceReadAloud`, `VoiceStopReading`), and screen/file viewers (`LatestPicture`, `PdfInfo`, `PdfPage`).
- `input_gated`: `SubmitInput` and `Resume` are Shell-only by default; external bus peers are rejected unless the user explicitly enables `clients.external_input` (which itself requires `shell_only` to turn on).
- `conditional`: `UpdateConfig` allows non-Shell Settings edits except enabling `clients.external_input`; `UpdateMemory` allows non-Shell (Settings) callers to edit or promote pending memories, and uses `from_shell` to emit a visible desktop notification whenever a memory is activated or rewritten outside the popup (ADR 0012).
- `public`: Read-only queries, settings reads, `Cancel`/`Pause`, `KillSwitch` (anyone may stop computer use; nothing is awaited before killing the worker), plus Settings-reachable maintenance/setup operations (`ForgetMemory`, `RevokeGrant`, `VoiceDownload`, `VoiceRemove`, `VoiceCheckMic`, `VoiceFixMic`, `VoiceTestSpeaker`, `SetupApply`, `ComputerAllowScreen`, `TestProvider`) that run in the separate GTK4 Settings process and never cross `shell_only` approval or live-capture gates. See [ipc-protocol.md](../reference/ipc-protocol.md) for the exact route-to-tier matrix verified by `test_architecture.py`.
- **ShellBridge (`src/shell/bridge.ts`):** Exported by the Shell extension for window listing/focus, clipboard, and app launching; only the unique bus name currently owning `com.andystmc.Mei1` may call it.

## 3. Policy Outside the Model & Taint/Provenance (`mei/guardrails/`)

- Every tool call is judged by `GuardrailEngine` (`mei/guardrails/engine.py`, rules in `mei/guardrails/rules/`) outside the LLM, using declared `Effects` and `Resource` subjects (never trusting model prose).
- **Provenance & taint:** Reading files, PDFs, clipboard text, window trees, or screen pictures taints the task (`tasks.tainted = 1`). Paths and arguments are traced against user messages, dropped files, and recalled memories (`mei/guardrails/provenance.py`).
- **Hard denies & safety floors (cannot be bypassed by presets or standing grants):**
  - **Hard denies (`deny`):** Protected secret stores (SSH private keys, GPG keys, keyrings, browser profile stores — `PathRules.denied()` in `mei/guardrails/path_rules.py`) are always refused outright.
  - **Ask-once floors (`ask`, scope `once` only):** Sensitive credential/config files (`.env`, shell/startup scripts — `PathRules.sensitive()`), writes to protected or code-execution folders, irreversible or unrecoverable destructive actions, and disclosure suggested by untrusted content (`grants.disclosure_scope` separates tool-level off-machine egress from cloud-model content disclosure per provider).
  - Untrusted content attempting to save long-term memories is routed to `pending_review` (`mei/agent/context/remember.py`).

## 4. Filesystem TOCTOU & Sandbox Jails

- **Descriptor-pinned filesystem operations (`mei/tools/builtin/fs_at.py`):** Open, stat, read, write, move, and trash operations hold directory file descriptors (`O_NOFOLLOW`, `O_DIRECTORY`, `renameat2`) so symlink swaps between policy evaluation and execution cannot redirect access. Cross-volume (`EXDEV`) moves verify file identity before unlinking and retain the source on concurrent writes, and worker threads own dedicated duplicated descriptors.
- **Sandboxed command execution (`mei/tools/sandbox/runner.py`, `mei/tools/sandbox/builder.py`):** Commands run inside `bubblewrap` with only explicitly approved folders bound (by `dir_fd`), secret subpaths masked (`PathRules.secrets_under`), optional network disabled by default, resource limits via `systemd-run --user --scope` when available, and live `inotify` watching (`mei/tools/os/watch.py`) that kills the command and withholds output if a secret filename appears mid-run.
- **Jailed workers:**
  - **Voice (`mei/channels/voice/jail.py`):** Runs `sherpa-onnx` and PipeWire I/O inside bubblewrap with no network and no host home access; audio stays in memory and capture suspends immediately on screen lock (`mei/channels/dbus/screen.py`).
  - **Computer use (`mei/tools/computer/jail.py`):** Runs `/usr/bin/python3` AT-SPI/Portal worker inside bubblewrap with no network, no host filesystem access, short time-bounded input leases, password-field handoff (scrubbing proposed values from actions, messages, and events), and an immediate Shell kill switch (`Super+Alt+Escape` or top-bar chip).
  - **PDF rendering (`mei/tools/os/pdf.py`):** Runs `pdfinfo`/`pdftoppm` inside bubblewrap on read-only input.

## 5. Secrets & Privacy

- **Keyring-only API keys (`mei/memory/secrets/keyring.py`, `dh_session.py`, `src/client/keyring/keyring.ts`, ADRs 0005–0006):** API keys live exclusively in the Secret Service keyring (`org.freedesktop.secrets`), negotiate a Diffie-Hellman encrypted session (`dh-ietf1024-sha256-aes128-cbc-pkcs7`) first (falling back to plain Secret Service transport with a logged warning only if the desktop keyring reports `NotSupported`), and never appear in SQLite, GSettings, Mei D-Bus messages, or logs.
- **Log & response redaction (`mei/ops/logging.py`, `mei/models/middleware/scrubbing.py`, `src/domain/state/redaction.ts`):** Runtime JSON logs, streaming replies, tool calls, model catalogs, and cloud STT outputs scrub bearer tokens, API key patterns (`sk-...`, `AIza...`), URL query secrets, and exact sent secret values.
- **Local vs. cloud disclosure (`mei/agent/context/assembler.py`):** Local-only memories and content produced by local models are excluded from cloud provider prompts; `privacy.cloud_files` (`pointed`, `always`, `never`) governs whether file contents may leave the machine, with outbound requests rebuilt fresh right before each send and retry.
- **Lock-screen notifications (`mei/channels/dbus/notices.py`):** Detached runtime notifications emit generic prompts without conversation titles or message text.

See [Comprehensive System Architecture](architecture.md) for visual diagrams of the trust boundaries, policy chain, and sandbox isolation layers.
