"""Domain operations on the store. Each mutation runs inside a caller's `Tx` and appends its event."""

import hashlib
import json
import sqlite3

import msgspec

from mei.domain.constants import JournalLimits
from mei.domain.states import TERMINAL, TaskState, check_transition
from mei.protocol import Config, Envelope, ProtocolError

from . import agent, memory
from .db import Source, Store, Tx, new_id, now_ms
from .views import ConversationView, MessageView, TaskView

TITLE_CHARS = 60


def make_title(text: str) -> str:
    title = " ".join(text.split())
    return title if len(title) <= TITLE_CHARS else title[: TITLE_CHARS - 1].rstrip() + "…"


def conversation_dict(row) -> ConversationView:
    return {"id": row["id"], "title": row["title"], "created_at": row["created_at"],
            "updated_at": row["updated_at"]}


def message_dict(row) -> MessageView:
    return {"id": row["id"], "conversation_id": row["conversation_id"], "task_id": row["task_id"],
            "role": row["role"], "content": row["content"], "thinking": row["thinking"],
            "metadata": json.loads(row["metadata"]), "created_at": row["created_at"]}


def task_dict(row) -> TaskView:
    return {"id": row["id"], "conversation_id": row["conversation_id"], "state": row["state"],
            "input_message_id": row["input_message_id"], "error": row["error"],
            "created_at": row["created_at"], "updated_at": row["updated_at"], "mode": row["mode"],
            "plan": json.loads(row["plan"]), "outcome": json.loads(row["outcome"]) if row["outcome"] else None}


def shown(message: MessageView | dict) -> bool:
    """Messages people see: not tool results, not the runtime's notes to the model."""
    return message["role"] in ("user", "assistant")


# ── Conversations and messages ──────────────────────────────────────────────


def get_conversation(src: Source, conversation_id: str) -> sqlite3.Row | None:
    return src.read_one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))


def create_conversation(tx: Tx, title: str) -> ConversationView:
    ts = now_ms()
    conv: ConversationView = {"id": new_id(), "title": make_title(title) or "New chat", "created_at": ts, "updated_at": ts}
    tx.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
               (conv["id"], conv["title"], ts, ts))
    tx.event("conversation.created", {"conversation": conv}, conversation_id=conv["id"])
    return conv


def add_message(tx: Tx, conversation_id: str, role: str, content: str, *, task_id: str | None = None,
                thinking: str | None = None, metadata: dict | None = None,
                message_id: str | None = None, tool_calls: list[dict] | None = None,
                replay: dict | None = None, action_id: str | None = None) -> MessageView:
    """Append a message. Only messages people see are announced; tool results and runtime notes
    are the model's transcript, and the UI learns about actions from their own events."""
    ts = now_ms()
    ordinal = tx.read_must("SELECT COALESCE(MAX(ordinal), 0) + 1 AS n FROM messages WHERE conversation_id = ?",
                     (conversation_id,))["n"]
    msg_id = message_id or new_id()
    tx.execute("INSERT INTO messages (id, conversation_id, task_id, ordinal, role, content, thinking, "
               "metadata, tool_calls, replay, action_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (msg_id, conversation_id, task_id, ordinal, role, content, thinking, json.dumps(metadata or {}),
                json.dumps(tool_calls) if tool_calls else None, json.dumps(replay) if replay else None,
                action_id, ts))
    message = message_dict(tx.read_must("SELECT * FROM messages WHERE id = ?", (msg_id,)))
    if shown(message):
        tx.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (ts, conversation_id))
        tx.event("message.completed", {"message": message}, conversation_id=conversation_id, task_id=task_id)
    return message


def history(store: Store, conversation_id: str, *, up_to_ordinal: int | None = None) -> list[MessageView]:
    sql = "SELECT * FROM messages WHERE conversation_id = ?"
    params: tuple = (conversation_id,)
    if up_to_ordinal is not None:
        sql += " AND ordinal <= ?"
        params += (up_to_ordinal,)
    return [message_dict(r) for r in store.read(sql + " ORDER BY ordinal", params)]


def delete_conversation(tx: Tx, conversation_id: str) -> None:
    if not tx.read_one("SELECT id FROM conversations WHERE id = ?", (conversation_id,)):
        raise ProtocolError("NotFound", "no such conversation")
    if conversation_id.startswith("legacy-"):
        record_legacy_imported(tx, (conversation_id,))
    tx.execute(
        "DELETE FROM events WHERE conversation_id = ? "
        "OR task_id IN (SELECT id FROM tasks WHERE conversation_id = ?) "
        "OR (type = 'grant.created' AND conversation_id IS NULL "
        "AND json_extract(payload, '$.grant.task_id') IN (SELECT id FROM tasks WHERE conversation_id = ?))",
        (conversation_id, conversation_id, conversation_id),
    )
    tx.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
    tx.event("conversation.deleted", {"conversation_id": conversation_id}, conversation_id=conversation_id)


def legacy_imported_ids(src: Source) -> set[str]:
    """Opaque legacy conversation IDs already imported (kept without content so deletions stay deleted)."""
    row = src.read_one("SELECT value FROM meta WHERE key = 'legacy_imported_ids'")
    if row is None:
        return set()
    try:
        parsed = json.loads(row["value"])
    except ValueError:
        return set()
    return {x for x in parsed if isinstance(x, str)} if isinstance(parsed, list) else set()


def record_legacy_imported(tx: Tx, conv_ids) -> None:
    ids = legacy_imported_ids(tx) | {c for c in conv_ids if isinstance(c, str) and c}
    if not ids:
        return
    tx.execute("INSERT INTO meta (key, value) VALUES ('legacy_imported_ids', ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
               (json.dumps(sorted(ids)),))


# ── Tasks and turns ─────────────────────────────────────────────────────────


def create_task(tx: Tx, conversation_id: str, input_message_id: str, provider: dict) -> TaskView:
    ts = now_ms()
    task_id = new_id()
    tx.execute("INSERT INTO tasks (id, conversation_id, input_message_id, state, provider, created_at, "
               "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
               (task_id, conversation_id, input_message_id, TaskState.ACCEPTED, json.dumps(provider), ts, ts))
    task = task_dict(tx.read_must("SELECT * FROM tasks WHERE id = ?", (task_id,)))
    tx.event("task.accepted", {"task": task}, conversation_id=conversation_id, task_id=task_id)
    return task


def get_task(src: Source, task_id: str) -> sqlite3.Row | None:
    return src.read_one("SELECT * FROM tasks WHERE id = ?", (task_id,))


def task(src: Source, task_id: str) -> sqlite3.Row:
    """A task the caller is working on, so it exists."""
    return src.read_must("SELECT * FROM tasks WHERE id = ?", (task_id,))


def set_task_state(tx: Tx, task_id: str, to: TaskState, *, error: str | None = None) -> TaskView:
    row = tx.read_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if row is None:
        raise ProtocolError("NotFound", "no such task")
    frm = TaskState(row["state"])
    check_transition(frm, to)
    tx.execute("UPDATE tasks SET state = ?, error = ?, updated_at = ? WHERE id = ?",
               (to, error, now_ms(), task_id))
    tx.event("task.state_changed", {"task_id": task_id, "from": frm, "to": to, "error": error},
             conversation_id=row["conversation_id"], task_id=task_id)
    return task_dict(tx.read_must("SELECT * FROM tasks WHERE id = ?", (task_id,)))


def blocking_task(tx: Tx, conversation_id: str):
    """The task that stops new input in this conversation, if any (INTERRUPTED doesn't block)."""
    placeholders = ",".join("?" for _ in TERMINAL)
    return tx.read_one(f"SELECT * FROM tasks WHERE conversation_id = ? AND state NOT IN ({placeholders}) "
                  "AND state != ? ORDER BY created_at DESC LIMIT 1",
                  (conversation_id, *TERMINAL, TaskState.INTERRUPTED))


def interrupted_tasks(tx: Tx, conversation_id: str) -> list:
    return tx.execute("SELECT * FROM tasks WHERE conversation_id = ? AND state = ?",
                      (conversation_id, TaskState.INTERRUPTED)).fetchall()


def begin_turn(tx: Tx, task_id: str, epoch: str, provider_label: dict) -> dict:
    task = tx.read_must("SELECT * FROM tasks WHERE id = ?", (task_id,))
    attempt = tx.read_must("SELECT COALESCE(MAX(attempt), 0) + 1 AS n FROM turns WHERE task_id = ?", (task_id,))["n"]
    turn = {"id": new_id(), "task_id": task_id, "attempt": attempt, "message_id": new_id()}
    tx.execute("INSERT INTO turns (id, task_id, attempt, epoch, message_id, state, started_at) "
               "VALUES (?, ?, ?, ?, ?, 'running', ?)",
               (turn["id"], task_id, attempt, epoch, turn["message_id"], now_ms()))
    tx.event("model.started", {"task_id": task_id, "turn_id": turn["id"], "attempt": attempt,
                               "message_id": turn["message_id"], "provider": provider_label},
             conversation_id=task["conversation_id"], task_id=task_id)
    return turn


def save_draft(store: Store, turn_id: str, text: str, thinking: str, chunk: int) -> None:
    with store.tx() as tx:
        tx.execute("UPDATE turns SET draft_text = ?, draft_thinking = ?, draft_chunk = ? WHERE id = ?",
                   (text, thinking, chunk, turn_id))


def finish_turn(tx: Tx, turn_id: str, state: str) -> None:
    tx.execute("UPDATE turns SET state = ?, finished_at = ? WHERE id = ?", (state, now_ms(), turn_id))


def latest_turn(src: Source, task_id: str) -> sqlite3.Row | None:
    return src.read_one("SELECT * FROM turns WHERE task_id = ? ORDER BY attempt DESC LIMIT 1", (task_id,))


# How a task ended, as Mei's reply when the model didn't give one (§18.2: every request gets a reply).
ENDED = {
    TaskState.COMPLETED: "I finished, but didn't say anything about it.",
    TaskState.BLOCKED: "I stopped before finishing.",
    TaskState.FAILED: "I couldn't finish this.",
    TaskState.CANCELLED: "Stopped.",
}


def finished_event(tx: Tx, task: TaskView, *, draft: dict | None = None, outcome: dict | None = None) -> None:
    if task["state"] in ENDED and _needs_reply(tx, task, outcome):
        # A reply that was streaming when it ended is that message, finished with how it ended.
        said = ((draft or {}).get("text") or "").strip()
        turn = latest_turn(tx, task["id"]) if said else None
        streaming = turn["message_id"] if turn and tx.read_one("SELECT 1 FROM messages WHERE id = ?",
                                                           (turn["message_id"],)) is None else None
        add_message(tx, task["conversation_id"], "assistant", _ending(task, said if streaming else ""),
                    task_id=task["id"], metadata={"ended": task["state"]}, message_id=streaming)
    if task["state"] in (TaskState.COMPLETED, TaskState.BLOCKED):
        memory.write_episode(tx, task)
    payload = {"task_id": task["id"], "state": task["state"], "error": task["error"]}
    if draft is not None:
        payload["draft"] = draft
    if outcome is not None:
        payload["outcome"] = outcome
    tx.event("task.finished", payload, conversation_id=task["conversation_id"], task_id=task["id"])


def _needs_reply(tx: Tx, task: TaskView, outcome: dict | None) -> bool:
    """The runtime ended it (stopped, failed, or blocked without the model's outcome): the person is told,
    whatever Mei said on the way. The model ended it (an answer, or an outcome): its words are the reply,
    unless it said nothing since the person last spoke."""
    if outcome is None and task["state"] != TaskState.COMPLETED:
        return True
    last = tx.read_one("SELECT role FROM messages WHERE (id = ? OR task_id = ?) AND role IN ('user', 'assistant') "
                  "AND trim(content) != '' ORDER BY ordinal DESC LIMIT 1", (task["input_message_id"], task["id"]))
    return last is None or last["role"] == "user"


def _ending(task: TaskView, said: str) -> str:
    """What was streamed before the end, if anything, then how it ended and why."""
    why = (task["error"] or "").strip()
    ended = ENDED[TaskState(task["state"])] + (" " + why[:1].upper() + why[1:] + ("" if why[-1] in ".!?)" else ".") if why else "")
    return f"{said}\n\n*{ended}*" if said else ended


# ── Idempotent commands ─────────────────────────────────────────────────────


def request_hash(method: str, args) -> str:
    return hashlib.sha256(method.encode() + b"\0" + msgspec.json.encode(args)).hexdigest()


def find_command(tx: Tx, command_id: str, method: str, digest: str) -> dict | None:
    row = tx.read_one("SELECT * FROM commands WHERE command_id = ?", (command_id,))
    if row is None:
        return None
    if row["method"] != method or row["request_hash"] != digest:
        raise ProtocolError("Conflict", "command_id was already used for a different request")
    return json.loads(row["result"])


def record_command(tx: Tx, command_id: str, method: str, digest: str, result: dict) -> None:
    tx.execute("INSERT INTO commands (command_id, method, request_hash, result, created_at) VALUES (?, ?, ?, ?, ?)",
               (command_id, method, digest, json.dumps(result), now_ms()))


# ── Config ──────────────────────────────────────────────────────────────────


def get_config(store: Store) -> tuple[int, Config]:
    row = store.read_must("SELECT revision, document FROM config WHERE id = 1")
    try:
        return int(row["revision"]), msgspec.json.decode(row["document"], type=Config)
    except msgspec.ValidationError:
        # An older runtime could have stored an out-of-range retention period: sanitize it safely
        # instead of crashing startup or running a destructive sweep.
        raw = json.loads(row["document"])
        if isinstance(raw, dict) and isinstance(raw.get("privacy"), dict):
            days = raw["privacy"].get("conversation_retention_days")
            if days is not None and (isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > 36_500):
                raw["privacy"]["conversation_retention_days"] = None
        return int(row["revision"]), msgspec.convert(raw, Config)


def put_config(tx: Tx, expected_revision: int, config: Config) -> int:
    row = tx.read_must("SELECT revision FROM config WHERE id = 1")
    if int(row["revision"]) != expected_revision:
        raise ProtocolError("Conflict", f"config revision is {row['revision']}, not {expected_revision}")
    revision = expected_revision + 1
    tx.execute("UPDATE config SET revision = ?, document = ? WHERE id = 1",
               (revision, msgspec.json.encode(config).decode()))
    tx.event("config.changed", {"revision": revision})
    return revision


# ── Reads for attach ────────────────────────────────────────────────────────


def message_origin(src: Source, message_id: str) -> tuple[str | None, str | None] | None:
    """Return `(task_id, metadata)` for `message_id`, or None if the message is absent."""
    row = src.read_one("SELECT task_id, metadata FROM messages WHERE id = ?", (message_id,))
    if row is None:
        return None
    return (str(row["task_id"]) if row["task_id"] else None, row["metadata"])


def list_conversations(store: Store) -> list[dict]:
    """Newest first, each with the state of its task in progress, if any (the popup's task list)."""
    placeholders = ",".join("?" for _ in TERMINAL)
    active = {r["conversation_id"]: r["state"] for r in store.read(
        f"SELECT conversation_id, state FROM tasks WHERE state NOT IN ({placeholders}) ORDER BY created_at",
        tuple(TERMINAL))}
    return [{**conversation_dict(r), "active": active.get(r["id"])}
            for r in store.read("SELECT * FROM conversations ORDER BY updated_at DESC")]


def conversation_snapshot(store: Store, conversation_id: str) -> dict:
    conv = store.read_one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
    if conv is None:
        raise ProtocolError("NotFound", "no such conversation")
    tasks = store.read("SELECT * FROM tasks WHERE conversation_id = ? ORDER BY created_at", (conversation_id,))
    extras = agent.tasks_extras(store, [t["id"] for t in tasks])
    snapshot_tasks = []
    for t in tasks:
        item = {**task_dict(t), **extras[t["id"]]}
        if t["state"] == TaskState.INTERRUPTED:
            turn = latest_turn(store, t["id"])
            if turn is not None:
                item["draft"] = {"text": turn["draft_text"], "thinking": turn["draft_thinking"]}
        snapshot_tasks.append(item)
    remembered = [memory.memory_view(r) for r in store.read(
        "SELECT * FROM memories WHERE source_conversation_id = ? ORDER BY created_at", (conversation_id,))]
    return {"conversation": conversation_dict(conv),
            "messages": [m for m in history(store, conversation_id) if shown(m)], "tasks": snapshot_tasks,
            "memories": remembered}


def events_after(store: Store, after_seq: int, scope: str) -> list[Envelope]:
    if scope == "all":
        rows = store.read("SELECT * FROM events WHERE seq > ? ORDER BY seq", (after_seq,))
    else:
        rows = store.read("SELECT * FROM events WHERE seq > ? AND (conversation_id = ? OR conversation_id IS NULL) "
                          "ORDER BY seq", (after_seq, scope))
    return [Envelope(type=r["type"], event_id=r["event_id"], epoch=r["epoch"], at=r["at"],
                     required=bool(r["required"]), seq=r["seq"], conversation_id=r["conversation_id"],
                     task_id=r["task_id"], payload=json.loads(r["payload"])) for r in rows]


# ── Encapsulated queries for core, voice, setup, and legacy ─────────────────

_EARLIER_FILTER = "role = 'user' OR (role = 'assistant' AND tool_calls IS NULL AND content != '')"
_TASK_COUNTERS = frozenset({"nudges", "guard_trips", "finish_attempts"})


def get_message(src: Source, message_id: str):
    return src.read_one("SELECT * FROM messages WHERE id = ?", (message_id,))


def require_message(src: Source, message_id: str):
    return src.read_must("SELECT * FROM messages WHERE id = ?", (message_id,))


def messages_by_ids(src: Source, message_ids: tuple[str, ...]) -> list:
    if not message_ids:
        return []
    out: list = []
    for start in range(0, len(message_ids), 500):
        chunk = message_ids[start:start + 500]
        marks = ",".join("?" for _ in chunk)
        out.extend(src.read(f"SELECT id, task_id, metadata FROM messages WHERE id IN ({marks})", chunk))
    return out


def tasks_by_ids(src: Source, task_ids: tuple[str, ...]) -> list:
    if not task_ids:
        return []
    out: list = []
    for start in range(0, len(task_ids), 500):
        chunk = task_ids[start:start + 500]
        marks = ",".join("?" for _ in chunk)
        out.extend(src.read(f"SELECT id, provider FROM tasks WHERE id IN ({marks})", chunk))
    return out


def current_task_messages(src: Source, conversation_id: str, task_id: str, input_ordinal: int) -> list:
    return src.read(
        "SELECT * FROM messages WHERE conversation_id = ? "
        "AND (ordinal = ? OR (task_id = ? AND ordinal > ?)) ORDER BY ordinal",
        (conversation_id, input_ordinal, task_id, input_ordinal),
    )


def earlier_visible_count(src: Source, conversation_id: str, before_ordinal: int) -> int:
    return int(src.read_must(
        f"SELECT count(*) AS n FROM messages WHERE conversation_id = ? AND ordinal < ? AND ({_EARLIER_FILTER})",
        (conversation_id, before_ordinal),
    )["n"])


def earlier_visible_page(src: Source, conversation_id: str, before_ordinal: int, limit: int) -> list:
    return src.read(
        f"SELECT * FROM messages WHERE conversation_id = ? AND ordinal < ? AND ({_EARLIER_FILTER}) "
        "ORDER BY ordinal DESC LIMIT ?",
        (conversation_id, before_ordinal, limit),
    )


def task_user_messages(src: Source, task_id: str, input_message_id: str) -> list:
    return src.read(
        "SELECT content, metadata FROM messages WHERE role = 'user' AND (id = ? OR task_id = ?) ORDER BY ordinal",
        (input_message_id, task_id),
    )


def has_user_message_after(src: Source, task_id: str, ordinal: int) -> bool:
    return src.read_one(
        "SELECT 1 FROM messages WHERE task_id = ? AND role = 'user' AND ordinal > ? LIMIT 1",
        (task_id, ordinal),
    ) is not None


def max_conversation_ordinal(src: Source, conversation_id: str) -> int:
    return int(src.read_must(
        "SELECT COALESCE(MAX(ordinal), 0) AS n FROM messages WHERE conversation_id = ?",
        (conversation_id,),
    )["n"])


def recent_user_contents(src: Source, limit: int) -> list[str]:
    return [r["content"] for r in src.read(
        "SELECT content FROM messages WHERE role = 'user' ORDER BY created_at DESC LIMIT ?", (limit,))]


def latest_task_for_conversation(src: Source, conversation_id: str):
    return src.read_one(
        "SELECT id, state FROM tasks WHERE conversation_id = ? ORDER BY created_at DESC LIMIT 1", (conversation_id,))


def non_terminal_tasks(src: Source) -> list:
    marks = ",".join("?" for _ in TERMINAL)
    return src.read(f"SELECT * FROM tasks WHERE state NOT IN ({marks})", tuple(TERMINAL))


def mark_lost_turns(tx: Tx, epoch: str) -> None:
    tx.execute("UPDATE turns SET state = 'lost' WHERE state = 'running' AND epoch != ?", (epoch,))


def update_turn_draft(tx: Tx, turn_id: str, text: str, thinking: str, chunk: int) -> None:
    tx.execute("UPDATE turns SET draft_text = ?, draft_thinking = ?, draft_chunk = ? WHERE id = ?",
               (text, thinking, chunk, turn_id))


def bump_task_call_budget(tx: Tx, task_id: str, extra: int) -> None:
    tx.execute("UPDATE tasks SET call_budget = MAX(call_budget, model_calls + ?) WHERE id = ?", (extra, task_id))


def extend_task_budgets(tx: Tx, task_id: str, extra_calls: int, extra_ms: int) -> None:
    tx.execute("UPDATE tasks SET call_budget = model_calls + ?, time_budget_ms = active_ms + ? WHERE id = ?",
               (extra_calls, extra_ms, task_id))


def record_model_call(tx: Tx, task_id: str, active_ms: int) -> None:
    tx.execute("UPDATE tasks SET model_calls = model_calls + 1, active_ms = active_ms + ? WHERE id = ?",
               (active_ms, task_id))


def increment_task_counter(tx: Tx, task_id: str, field: str) -> None:
    if field not in _TASK_COUNTERS:
        raise ValueError(f"invalid task counter: {field!r}")
    tx.execute(f"UPDATE tasks SET {field} = {field} + 1 WHERE id = ?", (task_id,))


def record_task_activity(tx: Tx, task_id: str, active_ms: int, tainted: bool) -> None:
    tx.execute("UPDATE tasks SET active_ms = active_ms + ?, tainted = MAX(tainted, ?) WHERE id = ?",
               (active_ms, int(tainted), task_id))


def mark_task_tainted(tx: Tx, task_id: str) -> None:
    tx.execute("UPDATE tasks SET tainted = 1 WHERE id = ?", (task_id,))


def set_task_outcome(tx: Tx, task_id: str, outcome: dict) -> None:
    tx.execute("UPDATE tasks SET outcome = ? WHERE id = ?", (json.dumps(outcome), task_id))


def set_task_recalled(tx: Tx, task_id: str, memory_ids: list[str]) -> None:
    tx.execute("UPDATE tasks SET recalled = ? WHERE id = ?", (json.dumps(memory_ids), task_id))


def active_tasks_using_tool_prefix(src: Source, prefix: str) -> list[str]:
    marks = ",".join("?" for _ in TERMINAL)
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = src.read(
        f"SELECT DISTINCT t.id FROM tasks t JOIN actions a ON a.task_id = t.id "
        f"WHERE a.tool LIKE ? ESCAPE '\\' AND t.state NOT IN ({marks})",
        (escaped + "%", *TERMINAL),
    )
    return [r["id"] for r in rows]


def stale_conversation_ids(src: Source, cutoff_ms: int) -> list[str]:
    return [r["id"] for r in src.read("SELECT id FROM conversations WHERE updated_at < ?", (cutoff_ms,))]


def get_meta(src: Source, key: str) -> str | None:
    row = src.read_one("SELECT value FROM meta WHERE key = ?", (key,))
    return row["value"] if row is not None else None


def set_meta(tx: Tx, key: str, value: str) -> None:
    tx.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
               (key, value))


def has_import(src: Source, source: str, digest: str) -> bool:
    return src.read_one("SELECT 1 FROM imports WHERE source = ? AND sha256 = ?", (source, digest)) is not None


def record_import(tx: Tx, source: str, digest: str, counts: dict) -> None:
    tx.execute("INSERT INTO imports (source, sha256, imported_at, counts) VALUES (?, ?, ?, ?)",
               (source, digest, now_ms(), json.dumps(counts)))


def conversation_exists(src: Source, conversation_id: str) -> bool:
    return src.read_one("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)) is not None


def insert_imported_conversation(tx: Tx, conversation_id: str, title: str, created_at: int, updated_at: int) -> None:
    tx.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
               (conversation_id, title, created_at, updated_at))


def insert_imported_message(tx: Tx, msg_id: str, conversation_id: str, ordinal: int, role: str,
                            content: str, thinking: str | None, metadata: str, created_at: int) -> None:
    tx.execute("INSERT INTO messages (id, conversation_id, task_id, ordinal, role, content, thinking, "
               "metadata, created_at) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?)",
               (msg_id, conversation_id, ordinal, role, content, thinking, metadata, created_at))


def prune_journals(
    tx: Tx,
    *,
    max_events: int | None = None,
    max_commands: int | None = None,
) -> tuple[int, int]:
    """Keep the append-only events and idempotency commands tables bounded across long-lived installs (REL-03).

    Returns `(pruned_events, pruned_commands)` while preserving the newest `max_events` events and
    `max_commands` command records so normal replay semantics remain intact.
    """
    ev_limit = JournalLimits.MAX_EVENTS if max_events is None else max_events
    cmd_limit = JournalLimits.MAX_COMMANDS if max_commands is None else max_commands
    ev_cur = tx.execute(
        "DELETE FROM events WHERE seq NOT IN (SELECT seq FROM events ORDER BY seq DESC LIMIT ?)",
        (ev_limit,),
    )
    cmd_cur = tx.execute(
        "DELETE FROM commands WHERE command_id NOT IN "
        "(SELECT command_id FROM commands ORDER BY created_at DESC LIMIT ?)",
        (cmd_limit,),
    )
    return (max(ev_cur.rowcount, 0), max(cmd_cur.rowcount, 0))


def queue_pending_deletes(tx: Tx, paths: list[str] | tuple[str, ...]) -> None:
    """Record disk paths to remove durably inside the deleting transaction (REL-103)."""
    ts = now_ms()
    for path in paths:
        tx.execute(
            "INSERT OR IGNORE INTO pending_deletes (path, created_at) VALUES (?, ?)",
            (path, ts),
        )


def list_pending_deletes(src: Source) -> list[tuple[int, str]]:
    """Pending disk-deletion records in FIFO order."""
    return [(int(r["id"]), str(r["path"])) for r in src.read("SELECT id, path FROM pending_deletes ORDER BY id")]


def complete_pending_deletes(tx: Tx, ids: list[int] | tuple[int, ...]) -> None:
    """Remove pending_deletes rows once their paths are gone from disk."""
    for row_id in ids:
        tx.execute("DELETE FROM pending_deletes WHERE id = ?", (row_id,))
