# Database Schema Reference

All runtime persistence lives in a single SQLite WAL database at `$XDG_DATA_HOME/mei/mei.db` (override with `MEI_DATA_DIR`).

**Ownership invariant:** Every SQL query and schema migration is encapsulated inside `runtime/src/mei/memory/store/` (enforced by [test_architecture.py](../../runtime/tests/unit/test_architecture.py)). Migrations in [migrations.py](../../runtime/src/mei/memory/store/migrations.py) are strictly forward-only, tracked via `meta.schema_version` (never `PRAGMA user_version`). Startup refuses to open a database whose `meta.schema_version` is newer than `len(MIGRATIONS)`, runs each pending migration inside its own transaction after writing a `VACUUM INTO` pre-migration backup, and retires backups after `PRAGMA quick_check` passes. Never edit a released migration entry—append a new one.

## Tables

| Table | Purpose | Key Columns & Notes |
|---|---|---|
| `meta` | Runtime metadata key-value store | `schema_version`, `epoch`, `setup` state, `legacy_imported_ids` |
| `config` | Singleton compare-and-set runtime settings | `id = 1`, `revision`, JSON `document` (no API keys—keys live in keyring) |
| `conversations` | Chat threads | `id`, `title`, `created_at`, `updated_at`; cascading delete removes messages/tasks/episodes |
| `messages` | Ordered conversation transcript | `id`, `conversation_id`, `task_id`, `ordinal` (unique per conversation), `role` (`user`, `assistant`, `system`, `tool`), `content`, `thinking`, `metadata`, `tool_calls`, `replay`, `action_id`, `created_at` |
| `tasks` | Agent task state machine and loop budgets | `id`, `conversation_id`, `input_message_id`, `state`, `provider`, `error`, `mode`, `tainted`, `plan`, `outcome`, `model_calls`, `call_budget`, `active_ms`, `time_budget_ms`, `finish_attempts`, `nudges`, `guard_trips`, `recalled`, `created_at`, `updated_at` |
| `turns` | Model inference attempts & streaming drafts | `id`, `task_id`, `attempt`, `epoch`, `message_id`, `state` (`running`, `done`, `lost`), `draft_text`, `draft_thinking`, `draft_chunk`, `started_at`, `finished_at` |
| `batches` | Per-assistant-message tool-call batches | `id`, `task_id`, `message_id`, `seen_ordinal`, `size`, `cursor`, `created_at` |
| `actions` | Durable capability execution ledger | `id`, `task_id`, `batch_id`, `position`, `call_id`, `tool`, `capability`, `version`, `arguments`, `params`, `params_hash`, `effects`, `resources`, `description`, `reason`, `execution`, `verification`, `disposition`, `decision`, `decision_reason`, `policy_version`, `grant_id`, `approval_id`, `result`, `error`, `epoch`, `created_at`, `started_at`, `finished_at` |
| `approvals` | Approval cards and user decisions | `id`, `task_id`, `action_id`, `params_hash`, `state` (`pending`, `allowed`, `denied`, `superseded`), `scope`, `card`, `decided_by`, `created_at`, `decided_at` |
| `grants` | Task-scoped and standing (`always`) capability grants | `id`, `task_id` (`NULL` for standing grants), `capability`, `resources`, `description`, `approval_id`, `discloses`, `disclosure_scope`, `created_at`, `revoked_at` |
| `input_requests` | Pending user prompts and handoffs | `id`, `task_id`, `action_id`, `kind` (`question`, `continue`, `in_doubt`, `handoff`), `spec`, `state` (`pending`, `answered`, `superseded`), `answer`, `created_at`, `answered_at` |
| `events` | Monotonic durable event journal for `Attach` replay | `seq` (`AUTOINCREMENT`), `event_id` (`UNIQUE`), `conversation_id`, `task_id`, `type`, `required`, `at`, `epoch`, `payload` |
| `commands` | Idempotency log for mutating D-Bus commands | `command_id` (`PK`), `method`, `request_hash`, `result`, `created_at` |
| `memories` | Long-term profile facts about the user | `id`, `kind` (`profile`), `text`, `provenance` (`user_stated`, `inferred`, `untrusted`), `status` (`active`, `pending_review`, `archived`), `sensitivity` (`normal`, `local_only`), `pinned`, `source_task_id`, `source_conversation_id`, `superseded_by`, `use_count`, `created_at`, `updated_at`, `last_used_at` |
| `episodes` | Compact summaries of completed/blocked tasks | `task_id` (`PK`), `conversation_id`, `summary`, `created_at` |
| `imports` | One-time legacy import checksum ledger | `(source, sha256)` (`PK`), `imported_at`, `counts` |
| `pending_deletes` | Durable disk-deletion queue for conversation backups, artifacts, and workspaces | `id` (`PK`), `path` (`UNIQUE`), `created_at` |

## Full-Text Search (FTS5) Indexes

Three contentless `unicode61` FTS5 virtual tables (`content='', contentless_delete=1`) are maintained automatically by SQLite triggers in the same transaction as base-table writes:

- `memories_fts` (`text`) — synced on `memories` `INSERT`, `UPDATE OF text`, `DELETE`.
- `episodes_fts` (`summary`) — synced on `episodes` `INSERT`, `UPDATE OF summary`, `DELETE`.
- `messages_fts` (`content`) — synced on `messages` `INSERT` and `DELETE` where `role IN ('user', 'assistant')`.

> **Operational invariant:** Mei never runs `VACUUM` directly against contentless rowid-keyed FTS5 indexes; `Store.reindex()` rebuilds all three indexes from canonical tables if ever needed.

## Migration History (Current Version: 11)

1. **v1:** Core chat tables (`conversations`, `messages`, `tasks`, `turns`, `events`, `commands`, `config`).
2. **v2:** `imports` table for idempotent legacy migration.
3. **v3:** Agent loop ledger (`batches`, `actions`, `approvals`, `grants`, `input_requests`), `tool` message role, and per-task loop/taint columns.
4. **v4:** Memory tables (`memories`, `episodes`), `tasks.recalled`, and FTS5 indexes + triggers.
5. **v5:** Rebuild `input_requests` to add `handoff` kind for computer-use password handoffs.
6. **v6:** Reset legacy `voice.end_pause_ms == 8000` default to `800`.
7. **v7:** Add `grants.discloses` flag for off-machine disclosure tracking.
8. **v8:** Move `user_stated` memories created during tainted tasks back to `pending_review` / `untrusted`.
9. **v9:** Add `episodes_fts_update` trigger for upsert summary updates and rebuild `episodes_fts`.
10. **v10:** Add `grants.disclosure_scope` JSON separating tool-level off-machine egress from per-provider cloud-model content disclosure (SEC-09).
11. **v11:** Add `pending_deletes` table recording conversation backup, artifact, and workspace paths inside deletion/retention transactions for crash-safe disk sweeping (REL-103).

See [Comprehensive System Architecture](../architecture/architecture.md#7-persistence--data-architecture) for the full Entity-Relationship diagram.
