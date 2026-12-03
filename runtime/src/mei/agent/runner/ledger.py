"""Transaction helpers the loop and the engine's commands share.

Every terminal action gets exactly one tool-result message, written in the same transaction that
makes it terminal and advances the batch cursor, so the stored transcript is always valid for every
provider (invariants 3 and 4).
"""

import json

from mei.domain.states import ACTION_TERMINAL, Disposition, Execution, TaskState
from mei.ops.logging import redact
from mei.memory.store import agent, repo
from mei.memory.store.db import Source, Store, Tx
from mei.memory.store.views import ActionView, ApprovalView, TaskView

MAX_STORED_OBSERVATION = 100_000


def finish_action(tx: Tx, task: TaskView, action, to: Execution, observation: str, *, is_error: bool,
                  **fields) -> ActionView:
    """Make `action` terminal, store the result the model will see, and move the cursor past it."""
    view = agent.update_action(tx, action["id"], to, **fields)
    repo.add_message(tx, task["conversation_id"], "tool", redact(observation)[:MAX_STORED_OBSERVATION],
                     task_id=task["id"], action_id=action["id"], metadata={"is_error": is_error})
    agent.advance_cursor(tx, action["batch_id"], action["position"])
    return view


def skip_rest(tx: Tx, task: TaskView, batch_id: str, why: str) -> None:
    """Every action of the batch not yet terminal ends here (§8.1 steer, §8.7 cancel).

    Callers invoke this only when no action is actively executing in flight (on steer while waiting
    for approval/input, before starting the next action, or when cancelling an idle/settled task).
    A STARTED action here is a pending handoff; an IN_DOUBT action is an unsettled restart step.
    """
    pending = agent.pending_input(tx, task["id"])
    for action in agent.batch_actions(tx, batch_id):
        state = Execution(action["execution"])
        if state in ACTION_TERMINAL:
            continue
        if state == Execution.STARTED:
            is_handoff = pending is not None and pending["kind"] == "handoff" and pending["action_id"] == action["id"]
            mutating = (json.loads(action["effects"] or "{}")).get("mutates", "no") != "no"
            disposition = Disposition.NONE if is_handoff or not mutating else Disposition.UNKNOWN
            finish_action(tx, task, action, Execution.CANCELLED, f"Not done: {why}.", is_error=True, disposition=disposition)
        elif state == Execution.IN_DOUBT:
            finish_action(tx, task, action, Execution.ABANDONED, f"Not settled: {why}.", is_error=True,
                          disposition=Disposition.UNKNOWN)
        elif state == Execution.AWAITING_APPROVAL:
            approval = (agent.get_approval(tx, action["approval_id"]) if action["approval_id"]
                        else agent.pending_approval(tx, task["id"]))
            if approval is not None and approval["state"] == "pending":
                agent.resolve_approval(tx, approval["id"], "superseded")
            finish_action(tx, task, action, Execution.SUPERSEDED, f"Not done: {why}.", is_error=True)
        else:
            finish_action(tx, task, action, Execution.SKIPPED, f"Skipped: {why}.", is_error=True)
    if pending is not None:
        agent.close_input_request(tx, pending["id"], "superseded")


def steer_pending(src: Source, task_id: str, seen_ordinal: int) -> bool:
    """Has the person written in this task since the model last looked?"""
    return repo.has_user_message_after(src, task_id, seen_ordinal)


def last_ordinal(store: Store, conversation_id: str) -> int:
    return repo.max_conversation_ordinal(store, conversation_id)


def cancel_now(tx: Tx, task_id: str, *, draft: dict | None = None, error: str | None = None) -> TaskView:
    """Stop a task that has no action in flight: settle its batch and inputs, then CANCELLED."""
    task = repo.task_dict(repo.task(tx, task_id))
    batch = agent.open_batch(tx, task_id)
    if batch is not None:
        skip_rest(tx, task, batch["id"], "the person stopped the task")
    request = agent.pending_input(tx, task_id)
    if request is not None:
        agent.close_input_request(tx, request["id"], "superseded")
    if TaskState(task["state"]) != TaskState.CANCEL_REQUESTED:
        repo.set_task_state(tx, task_id, TaskState.CANCEL_REQUESTED)
    task = repo.set_task_state(tx, task_id, TaskState.CANCELLED, error=error)
    repo.finished_event(tx, task, draft=draft)
    return task


def mutated(src: Source, task_id: str) -> bool:
    """Did any action of this task change, or possibly change, something?"""
    for action in agent.task_actions(src, task_id):
        effects = json.loads(action["effects"]) if action["effects"] else {}
        if effects.get("mutates", "no") != "no" \
                and action["disposition"] in (Disposition.CONFIRMED, Disposition.UNKNOWN):
            return True
    return False


def request_approval(tx: Tx, task: TaskView, action_id: str, params_hash: str, card: dict) -> ApprovalView:
    approval = agent.create_approval(tx, task, action_id, params_hash, card)
    agent.set_action_approval(tx, action_id, approval["id"])
    if TaskState(repo.task(tx, task["id"])["state"]) != TaskState.WAITING_APPROVAL:
        repo.set_task_state(tx, task["id"], TaskState.WAITING_APPROVAL)
    return approval


def reask(tx: Tx, task: TaskView, action, *, card: dict | None = None, **fields) -> None:
    """The approval no longer holds: its params or its target changed, or it was for one go and Mei
    restarted. `card`: a fresh one for what it would touch now; otherwise the old card is shown again."""
    old = agent.get_approval(tx, action["approval_id"]) if action["approval_id"] else None
    shown: dict
    if card is not None:
        shown = card
    elif old:
        shown = json.loads(old["card"])
    else:
        shown = {"title": action["description"], "capability": action["capability"],
                 "resources": json.loads(action["resources"]), "effects": [],
                 "scopes": ["once"], "default_scope": "once", "scope_text": {"once": "Allow once"}}
    # A new card replaces the old attempt's authority. Keep its uncertain disposition, but don't
    # mistake a fresh approval for one consumed under the previous runtime's epoch.
    agent.update_action(tx, action["id"], Execution.AWAITING_APPROVAL, epoch=None, **fields)
    request_approval(tx, task, action["id"], action["params_hash"], shown)


IN_DOUBT_CHOICES = ("It happened", "It didn't happen", "I'm not sure")


def ask_in_doubt(tx: Tx, task: TaskView, action) -> None:
    spec = {"question": f"Mei restarted while doing this: “{action['description']}”. Did it happen?",
            "choices": list(IN_DOUBT_CHOICES), "fields": []}
    agent.create_input_request(tx, task, "in_doubt", spec, action_id=action["id"])
    repo.set_task_state(tx, task["id"], TaskState.WAITING_INPUT)
