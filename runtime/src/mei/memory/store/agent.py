"""The action ledger (§7): batches, actions, approvals, input requests, grants, and the task's plan.

Every change runs inside a caller's `Tx` and appends its durable event, so the UI's projection and
recovery both read the same history.
"""

import json
import sqlite3

import msgspec

from mei.domain.states import ACTION_TERMINAL, Execution, check_action_transition
from mei.domain.types import DisclosureScope

from mei.ops.runtime import need

from .db import Source, Tx, new_id, now_ms
from .views import ActionView, ApprovalView, GrantView, InputRequestView, TaskView

_DECIDED = frozenset({Execution.AUTHORIZED, Execution.AWAITING_APPROVAL, Execution.POLICY_DENIED, Execution.REJECTED})



def _loads(text: str | None):
    return json.loads(text) if text else None


def action_view(row) -> ActionView:
    """What the UI shows of an action: no observation content, which can be large and private."""
    result = _loads(row["result"]) or {}
    return {"id": row["id"], "task_id": row["task_id"], "batch_id": row["batch_id"], "message_id": row["message_id"],
            "position": row["position"],
            "tool": row["tool"], "capability": row["capability"], "description": row["description"],
            "execution": row["execution"], "verification": row["verification"], "disposition": row["disposition"],
            "decision": row["decision"], "decision_reason": row["decision_reason"], "error": row["error"],
            "summary": result.get("summary", ""), "effects": _loads(row["effects"]),
            "resources": json.loads(row["resources"]), "undo_recorded": bool(result.get("undo")),
            "pictures": len(result.get("images") or []),
            "created_at": row["created_at"], "finished_at": row["finished_at"]}


def pictured_actions(src: Source, conversation_id: str, task_id: str | None = None, limit: int = 5) -> list:
    """The newest actions that kept a picture (computer use's look at the screen), newest first."""
    sql = ("SELECT a.id, a.task_id, a.result, a.finished_at FROM actions a JOIN tasks t ON t.id = a.task_id "
           "WHERE t.conversation_id = ? AND json_array_length(a.result, '$.images') > 0")
    params: tuple = (conversation_id,)
    if task_id is not None:
        sql += " AND a.task_id = ?"
        params += (task_id,)
    return src.read(sql + " ORDER BY a.finished_at DESC, a.created_at DESC LIMIT ?", (*params, limit))


# ── Batches and actions ─────────────────────────────────────────────────────


def create_batch(tx: Tx, task: TaskView, message_id: str, calls: list[dict], seen_ordinal: int) -> str:
    """One batch per assistant message with tool calls; all its actions PROPOSED in this same
    transaction as the message (invariant 3). `seen_ordinal`: the last message the model had seen
    when it made these calls; anything the person sent after it is a steer."""
    batch_id = new_id()
    ts = now_ms()
    tx.execute("INSERT INTO batches (id, task_id, message_id, seen_ordinal, size, created_at) VALUES (?, ?, ?, ?, ?, ?)",
               (batch_id, task["id"], message_id, seen_ordinal, len(calls), ts))
    for position, call in enumerate(calls):
        action_id = new_id()
        tx.execute("INSERT INTO actions (id, task_id, batch_id, position, call_id, tool, arguments, execution, "
                   "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (action_id, task["id"], batch_id, position, call["id"], call["name"], call["arguments"],
                    Execution.PROPOSED, ts))
        _announce(tx, task["conversation_id"], "action.proposed",
                  tx.read_must(f"{_ACTIONS} WHERE a.id = ?", (action_id,)))
    return batch_id


def open_batch(src: Source, task_id: str) -> sqlite3.Row | None:
    """The task's batch with actions still to process, if any (there is at most one)."""
    return src.read_one("SELECT * FROM batches WHERE task_id = ? AND cursor < size ORDER BY created_at DESC LIMIT 1",
                (task_id,))


_ACTIONS = "SELECT a.*, b.message_id FROM actions a JOIN batches b ON b.id = a.batch_id"


def batch_actions(src: Source, batch_id: str) -> list:
    return src.read(f"{_ACTIONS} WHERE a.batch_id = ? ORDER BY a.position", (batch_id,))


def task_actions(src: Source, task_id: str) -> list:
    return src.read(f"{_ACTIONS} WHERE a.task_id = ? ORDER BY a.created_at, a.position", (task_id,))


def get_action(src: Source, action_id: str) -> sqlite3.Row | None:
    return src.read_one(f"{_ACTIONS} WHERE a.id = ?", (action_id,))


_ACTION_COLUMNS = frozenset({
    "capability", "version", "params", "params_hash", "effects", "resources", "description", "reason",
    "verification", "disposition", "decision", "decision_reason", "policy_version",
    "grant_id", "approval_id", "result", "error", "epoch", "started_at", "finished_at",
})


def update_action(tx: Tx, action_id: str, to: Execution, **fields) -> ActionView:
    """Move an action to `to` (checked against §7.3) and set other columns in the same write."""
    bad = set(fields) - _ACTION_COLUMNS
    if bad:
        raise ValueError(f"invalid action column(s): {sorted(bad)}")
    row = need(get_action(tx, action_id))
    frm = Execution(row["execution"])
    if frm != to:
        check_action_transition(frm, to)
    ts = now_ms()
    values = {"execution": to, **{k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in fields.items()}}
    if to == Execution.STARTED:
        values.setdefault("started_at", ts)
    if to in ACTION_TERMINAL:
        values.setdefault("finished_at", ts)
    tx.execute(f"UPDATE actions SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?", (*values.values(), action_id))
    updated = need(get_action(tx, action_id))
    kind = ("policy.decided" if frm == Execution.PROPOSED and to in _DECIDED else "action.started" if to == Execution.STARTED
            else "action.finished" if to in ACTION_TERMINAL else "action.updated")
    conversation_id = tx.read_must("SELECT conversation_id FROM tasks WHERE id = ?", (row["task_id"],))["conversation_id"]
    _announce(tx, conversation_id, kind, updated)
    return action_view(updated)


def batch_action_at(src: Source, batch_id: str, position: int):
    return src.read_must("SELECT * FROM actions WHERE batch_id = ? AND position = ?", (batch_id, position))


def batch_seen_ordinal(src: Source, batch_id: str) -> int:
    return int(src.read_must("SELECT seen_ordinal FROM batches WHERE id = ?", (batch_id,))["seen_ordinal"])


def task_batches_by_message(src: Source, task_id: str) -> dict[str, str]:
    return {r["message_id"]: r["id"] for r in src.read("SELECT id, message_id FROM batches WHERE task_id = ?", (task_id,))}


def succeeded_action_results(src: Source, task_id: str) -> list:
    return src.read("SELECT result FROM actions WHERE task_id = ? AND execution = 'SUCCEEDED'", (task_id,))


def succeeded_actions_for_tasks(src: Source, task_ids: set[str]) -> list:
    if not task_ids:
        return []
    ordered = sorted(task_ids)
    out: list = []
    for start in range(0, len(ordered), 500):
        chunk = tuple(ordered[start:start + 500])
        marks = ",".join("?" for _ in chunk)
        out.extend(src.read(
            f"SELECT * FROM actions WHERE task_id IN ({marks}) AND execution = 'SUCCEEDED' "
            "AND capability NOT IN ('plan.update', 'ask_user', 'task.finish') ORDER BY created_at",
            chunk,
        ))
    out.sort(key=lambda r: r["created_at"])
    return out


def set_action_proposal(tx: Tx, action_id: str, resources: list, effects: dict, description: str) -> ActionView:
    tx.execute("UPDATE actions SET resources = ?, effects = ?, description = ? WHERE id = ?",
               (json.dumps(resources), json.dumps(effects), description, action_id))
    updated = need(get_action(tx, action_id))
    conversation_id = tx.read_must("SELECT conversation_id FROM tasks WHERE id = ?", (updated["task_id"],))["conversation_id"]
    _announce(tx, conversation_id, "action.updated", updated)
    return action_view(updated)


def set_action_approval(tx: Tx, action_id: str, approval_id: str) -> None:
    tx.execute("UPDATE actions SET approval_id = ? WHERE id = ?", (approval_id, action_id))


def _redact_json_text_field(raw: str | None) -> str | None:
    if not raw:
        return raw
    try:
        parsed = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(parsed, dict) and isinstance(parsed.get("text"), str) and parsed["text"]:
        parsed["text"] = "[redacted]"
        return json.dumps(parsed, sort_keys=True)
    return raw


def scrub_sensitive_action(tx: Tx, action_id: str, *, description: str | None = None) -> ActionView:
    """Scrub proposed sensitive text from persisted action, message tool_calls, approval card, and events (SEC-07)."""
    row = need(get_action(tx, action_id))
    new_args = _redact_json_text_field(row["arguments"])
    new_params = _redact_json_text_field(row["params"])
    new_desc = description if description is not None else row["description"]
    tx.execute(
        "UPDATE actions SET arguments = ?, params = ?, description = ? WHERE id = ?",
        (new_args, new_params, new_desc, action_id),
    )
    # Scrub matching tool_call entry in the originating assistant message so replay never sees it.
    msg_row = tx.read_one("SELECT id, tool_calls FROM messages WHERE id = ?", (row["message_id"],))
    if msg_row and msg_row["tool_calls"]:
        try:
            tool_calls = json.loads(msg_row["tool_calls"])
        except ValueError:
            tool_calls = None
        if isinstance(tool_calls, list):
            changed = False
            for tc in tool_calls:
                if isinstance(tc, dict) and tc.get("id") == row["call_id"]:
                    redacted = _redact_json_text_field(tc.get("arguments"))
                    if redacted != tc.get("arguments"):
                        tc["arguments"] = redacted
                        changed = True
            if changed:
                tx.execute("UPDATE messages SET tool_calls = ? WHERE id = ?", (json.dumps(tool_calls), msg_row["id"]))
    # Scrub any prior approval card or durable event referencing this action if late detection triggered.
    if row["approval_id"]:
        app_row = tx.read_one("SELECT id, card FROM approvals WHERE id = ?", (row["approval_id"],))
        if app_row and app_row["card"]:
            try:
                card = json.loads(app_row["card"])
            except ValueError:
                card = None
            if isinstance(card, dict) and card.get("title") != new_desc:
                card["title"] = new_desc
                tx.execute("UPDATE approvals SET card = ? WHERE id = ?", (json.dumps(card), app_row["id"]))
    for ev_row in tx.read(
        "SELECT seq, payload FROM events WHERE task_id = ? AND type IN ('policy.decided', 'action.started', 'action.updated', 'approval.requested')",
        (row["task_id"],),
    ):
        try:
            payload = json.loads(ev_row["payload"])
        except ValueError:
            continue
        ev_changed = False
        act_obj = payload.get("action")
        if isinstance(act_obj, dict) and act_obj.get("id") == action_id and act_obj.get("description") != new_desc:
            act_obj["description"] = new_desc
            ev_changed = True
        app_obj = payload.get("approval")
        if isinstance(app_obj, dict) and app_obj.get("action_id") == action_id:
            card_obj = app_obj.get("card")
            if isinstance(card_obj, dict) and card_obj.get("title") != new_desc:
                card_obj["title"] = new_desc
                ev_changed = True
        if ev_changed:
            tx.execute("UPDATE events SET payload = ? WHERE seq = ?", (json.dumps(payload), ev_row["seq"]))
    updated = tx.read_must(f"{_ACTIONS} WHERE a.id = ?", (action_id,))
    conv_id = tx.read_must("SELECT conversation_id FROM tasks WHERE id = ?", (row["task_id"],))["conversation_id"]
    _announce(tx, conv_id, "action.updated", updated)
    return action_view(updated)


def count_recent_similar_actions(src: Source, task_id: str, action_id: str, capability: str, params_hash: str) -> int:
    row = src.read_must(
        "SELECT COUNT(*) AS n FROM actions WHERE task_id = ? AND id != ? AND capability = ? AND params_hash = ? "
        "AND rowid > COALESCE((SELECT MAX(rowid) FROM actions WHERE task_id = ? AND execution = 'SUCCEEDED' "
        "AND NOT (capability = ? AND params_hash = ?)), 0)",
        (task_id, action_id, capability, params_hash, task_id, capability, params_hash),
    )
    return int(row["n"])


def mark_prior_approvals(tx: Tx, task_id: str, execution: str) -> None:
    tx.execute("UPDATE actions SET epoch = 'prior' WHERE task_id = ? AND execution = ? "
               "AND approval_id IS NOT NULL AND (epoch IS NULL OR epoch = '')",
               (task_id, execution))


def action_effects(src: Source, action_id: str) -> dict | None:
    row = src.read_one("SELECT effects FROM actions WHERE id = ?", (action_id,))
    return json.loads(row["effects"]) if row and row["effects"] else None


def task_observations(src: Source, task_id: str) -> list:
    return src.read(
        "SELECT a.result, m.content FROM actions a JOIN messages m ON m.action_id = a.id "
        "WHERE a.task_id = ? AND a.result IS NOT NULL",
        (task_id,),
    )


def task_has_sensitive_action(src: Source, task_id: str) -> bool:
    """True if any action in `task_id` recorded a sensitive-content read result."""
    return src.read_one(
        "SELECT 1 FROM actions WHERE task_id = ? AND json_extract(result, '$.sensitive') = 1 LIMIT 1",
        (task_id,),
    ) is not None


def advance_cursor(tx: Tx, batch_id: str, position: int) -> None:
    tx.execute("UPDATE batches SET cursor = MAX(cursor, ?) WHERE id = ?", (position + 1, batch_id))


def _announce(tx: Tx, conversation_id: str, kind: str, row) -> None:
    tx.event(kind, {"action": action_view(row)}, conversation_id=conversation_id, task_id=row["task_id"], required=False)


# ── Approvals ───────────────────────────────────────────────────────────────


def create_approval(tx: Tx, task: TaskView, action_id: str, params_hash: str, card: dict) -> ApprovalView:
    approval: ApprovalView = {"id": new_id(), "task_id": task["id"], "action_id": action_id, "state": "pending", "card": card,
                              "created_at": now_ms()}
    tx.execute("INSERT INTO approvals (id, task_id, action_id, params_hash, state, card, created_at) "
               "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
               (approval["id"], task["id"], action_id, params_hash, json.dumps(card), approval["created_at"]))
    # Required: a client that can't show approval cards must say it needs an update, not stall silently.
    tx.event("approval.requested", {"approval": approval}, conversation_id=task["conversation_id"], task_id=task["id"])
    return approval


def get_approval(src: Source, approval_id: str) -> sqlite3.Row | None:
    return src.read_one("SELECT * FROM approvals WHERE id = ?", (approval_id,))


def pending_approval(src: Source, task_id: str) -> sqlite3.Row | None:
    return src.read_one("SELECT * FROM approvals WHERE task_id = ? AND state = 'pending'", (task_id,))


def resolve_approval(tx: Tx, approval_id: str, state: str, *, scope: str | None = None,
                     decided_by: str | None = None) -> None:
    row = need(get_approval(tx, approval_id))
    tx.execute("UPDATE approvals SET state = ?, scope = ?, decided_by = ?, decided_at = ? WHERE id = ?",
               (state, scope, decided_by, now_ms(), approval_id))
    conversation_id = tx.read_must("SELECT conversation_id FROM tasks WHERE id = ?", (row["task_id"],))["conversation_id"]
    tx.event("approval.resolved", {"approval_id": approval_id, "action_id": row["action_id"], "state": state,
                                   "scope": scope}, conversation_id=conversation_id, task_id=row["task_id"])


def approval_view(row) -> ApprovalView:
    return {"id": row["id"], "task_id": row["task_id"], "action_id": row["action_id"], "state": row["state"],
            "card": json.loads(row["card"]), "created_at": row["created_at"]}


# ── Input requests ──────────────────────────────────────────────────────────


def create_input_request(tx: Tx, task: TaskView, kind: str, spec: dict, action_id: str | None = None) -> InputRequestView:
    request: InputRequestView = {"id": new_id(), "task_id": task["id"], "action_id": action_id, "kind": kind, "spec": spec,
                                 "state": "pending", "created_at": now_ms()}
    tx.execute("INSERT INTO input_requests (id, task_id, action_id, kind, spec, state, created_at) "
               "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
               (request["id"], task["id"], action_id, kind, json.dumps(spec), request["created_at"]))
    tx.event("input.requested", {"request": request}, conversation_id=task["conversation_id"], task_id=task["id"])
    return request


def get_input_request(src: Source, request_id: str) -> sqlite3.Row | None:
    return src.read_one("SELECT * FROM input_requests WHERE id = ?", (request_id,))


def pending_input(src: Source, task_id: str) -> sqlite3.Row | None:
    return src.read_one("SELECT * FROM input_requests WHERE task_id = ? AND state = 'pending'", (task_id,))


def close_input_request(tx: Tx, request_id: str, state: str, answer=None) -> None:
    row = need(get_input_request(tx, request_id))
    tx.execute("UPDATE input_requests SET state = ?, answer = ?, answered_at = ? WHERE id = ?",
               (state, json.dumps(answer) if answer is not None else None, now_ms(), request_id))
    conversation_id = tx.read_must("SELECT conversation_id FROM tasks WHERE id = ?", (row["task_id"],))["conversation_id"]
    tx.event("input.answered", {"request_id": request_id, "state": state}, conversation_id=conversation_id,
             task_id=row["task_id"])


def input_view(row) -> InputRequestView:
    return {"id": row["id"], "task_id": row["task_id"], "action_id": row["action_id"], "kind": row["kind"],
            "spec": json.loads(row["spec"]), "state": row["state"], "created_at": row["created_at"]}


# ── Plan ────────────────────────────────────────────────────────────────────


def set_plan(tx: Tx, task_id: str, plan: dict) -> None:
    tx.execute("UPDATE tasks SET plan = ?, updated_at = ? WHERE id = ?", (json.dumps(plan), now_ms(), task_id))
    conversation_id = tx.read_must("SELECT conversation_id FROM tasks WHERE id = ?", (task_id,))["conversation_id"]
    tx.event("plan.updated", {"task_id": task_id, "plan": plan}, conversation_id=conversation_id, task_id=task_id,
             required=False)


# ── Grants ──────────────────────────────────────────────────────────────────


def create_grant(tx: Tx, *, task_id: str | None, capability: str, rules: list[dict], description: str,
                 approval_id: str | None, discloses: bool = False,
                 disclosure: DisclosureScope | None = None) -> dict:
    """Persist an approval grant with structured disclosure scope separating tool egress from model content.

    `discloses` keeps the legacy column reflecting tool-level off-machine egress only; `disclosure`
    records the full `DisclosureScope` JSON so tool egress and per-provider model content never conflate.
    """
    grant = {"id": new_id(), "task_id": task_id, "capability": capability, "rules": rules,
             "description": description, "created_at": now_ms()}
    tool_discloses = disclosure.tool_off_machine if disclosure is not None else discloses
    scope_json = json.dumps(msgspec.to_builtins(disclosure)) if disclosure is not None else None
    tx.execute(
        "INSERT INTO grants (id, task_id, capability, resources, description, approval_id, created_at, "
        "discloses, disclosure_scope) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (grant["id"], task_id, capability, json.dumps(rules), description, approval_id, grant["created_at"],
         int(tool_discloses), scope_json),
    )
    conversation_id = None
    if task_id is not None:
        task_row = tx.read_one("SELECT conversation_id FROM tasks WHERE id = ?", (task_id,))
        if task_row is not None:
            conversation_id = task_row["conversation_id"]
    tx.event("grant.created", {"grant": grant}, conversation_id=conversation_id, task_id=task_id, required=False)
    return grant


def grant_disclosure(src: Source, grant_row) -> DisclosureScope:
    """Resolve a grant's structured `DisclosureScope`, failing closed for legacy boolean-only grants (SEC-09).

    Legacy grants (`disclosure_scope IS NULL`) retain their local-operation rules, but only authorize
    off-machine tool egress or cloud-model content when their originating approval card proves the
    specific disclosure channel and provider.
    """
    cols = set(grant_row.keys())
    raw = grant_row["disclosure_scope"] if "disclosure_scope" in cols else None
    if raw:
        try:
            return msgspec.convert(json.loads(raw), DisclosureScope)
        except (ValueError, msgspec.ValidationError):
            return DisclosureScope()
    approval_id = grant_row["approval_id"] if "approval_id" in cols else None
    if not approval_id:
        return DisclosureScope()
    approval = get_approval(src, approval_id)
    if approval is None or approval["state"] != "allowed":
        return DisclosureScope()
    try:
        card = json.loads(approval["card"])
    except ValueError:
        return DisclosureScope()
    disc = card.get("disclosure") if isinstance(card, dict) else None
    if not isinstance(disc, dict):
        return DisclosureScope()
    cloud = bool(disc.get("cloud"))
    provider_id = str(disc.get("provider_id") or "") if cloud else ""
    # Only explicit `tool_off_machine` proves tool egress; legacy `off_machine` conflated content reads.
    return DisclosureScope(
        tool_off_machine=bool(disc.get("tool_off_machine")),
        content=bool(cloud and disc.get("content") and provider_id),
        screen=bool(cloud and disc.get("screen") and provider_id),
        cloud=cloud,
        provider_id=provider_id,
        provider_label=str(disc.get("provider_label") or "") if cloud else "",
        cloud_files=str(disc.get("cloud_files") or "") if cloud else "",
    )


def get_grant(src: Source, grant_id: str) -> sqlite3.Row | None:
    return src.read_one("SELECT * FROM grants WHERE id = ?", (grant_id,))


def active_grants(src: Source, task_id: str) -> list:
    """Grants that can cover this task's actions: its own, and the persistent ones."""
    return src.read("SELECT * FROM grants WHERE revoked_at IS NULL AND (task_id = ? OR task_id IS NULL) "
                     "ORDER BY created_at", (task_id,))


def persistent_grants(src: Source) -> list:
    return src.read("SELECT * FROM grants WHERE revoked_at IS NULL AND task_id IS NULL ORDER BY created_at")


def revoke_grant(tx: Tx, grant_id: str) -> bool:
    if tx.read_one("SELECT id FROM grants WHERE id = ? AND revoked_at IS NULL", (grant_id,)) is None:
        return False
    tx.execute("UPDATE grants SET revoked_at = ? WHERE id = ?", (now_ms(), grant_id))
    tx.event("grant.revoked", {"grant_id": grant_id}, required=False)
    return True


def grant_view(row) -> GrantView:
    return {"id": row["id"], "task_id": row["task_id"], "capability": row["capability"],
            "rules": json.loads(row["resources"]), "description": row["description"], "created_at": row["created_at"]}


# ── Snapshot ────────────────────────────────────────────────────────────────


def tasks_extras(src: Source, task_ids: list[str]) -> dict[str, dict]:
    """Bulk-load actions, pending approval, and pending input for many tasks in O(1) queries."""
    extras: dict[str, dict] = {tid: {"actions": [], "approval": None, "input_request": None} for tid in task_ids}
    if not task_ids:
        return extras
    # Chunk at 500 to stay well under SQLite's variable limit even for huge conversations.
    for start in range(0, len(task_ids), 500):
        chunk = tuple(task_ids[start:start + 500])
        marks = ",".join("?" for _ in chunk)
        for row in src.read(f"{_ACTIONS} WHERE a.task_id IN ({marks}) ORDER BY a.created_at, a.position", chunk):
            extras[row["task_id"]]["actions"].append(action_view(row))
        for row in src.read(f"SELECT * FROM approvals WHERE task_id IN ({marks}) AND state = 'pending'", chunk):
            if extras[row["task_id"]]["approval"] is None:
                extras[row["task_id"]]["approval"] = approval_view(row)
        for row in src.read(f"SELECT * FROM input_requests WHERE task_id IN ({marks}) AND state = 'pending'", chunk):
            if extras[row["task_id"]]["input_request"] is None:
                extras[row["task_id"]]["input_request"] = input_view(row)
    return extras
