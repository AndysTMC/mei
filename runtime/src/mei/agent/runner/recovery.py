"""Startup reconciliation (§15): what each task and action found mid-way becomes.

| Found                                  | Becomes                                                       |
|----------------------------------------|---------------------------------------------------------------|
| task ACCEPTED                          | started                                                       |
| model call in flight                   | task INTERRUPTED with its draft; never re-sent automatically  |
| action STARTED, no result              | IN_DOUBT: re-run if idempotent, else probed, else asked       |
| action AUTHORIZED by a one-time card   | asked again: that approval doesn't outlive the runtime        |
| action AUTHORIZED by policy or a grant | kept                                                          |
| action AWAITING_APPROVAL / a question  | still waiting                                                 |
| task CANCEL_REQUESTED                  | CANCELLED, with every open action settled                     |

A task that was running comes back INTERRUPTED (the person resumes it), unless it now waits for an
approval. Nothing is re-executed here; the loop does that on resume.
"""

import json

from mei.domain.states import Disposition, Execution, TaskState
from mei.memory.store import agent, repo
from mei.memory.store.db import Tx
from mei.memory.store.views import TaskView

from mei.agent.runner import ledger



def reconcile(tx: Tx, epoch: str) -> list[str]:
    """Settle everything the previous runtime left; returns the tasks to start now."""
    repo.mark_lost_turns(tx, epoch)
    to_start: list[str] = []
    for row in repo.non_terminal_tasks(tx):
        state = TaskState(row["state"])
        task = repo.task_dict(row)
        if state == TaskState.ACCEPTED:
            to_start.append(row["id"])
            continue
        _in_doubt(tx, row["id"], epoch, cancelled=state == TaskState.CANCEL_REQUESTED, task=task)
        if state == TaskState.CANCEL_REQUESTED:
            ledger.cancel_now(tx, row["id"], draft=draft(tx, row["id"]))
        elif state in (TaskState.RUNNING, TaskState.VERIFYING, TaskState.WAITING_RESOURCE):
            if state == TaskState.RUNNING and _reask_one_time_approvals(tx, task):
                continue
            _mark_prior_approvals(tx, row["id"], epoch)
            # The model call or an action was in flight. Don't re-send automatically: the upstream
            # call may already have been billed, and the person should see what happened first.
            final = repo.set_task_state(tx, row["id"], TaskState.INTERRUPTED, error="Mei stopped while working on this")
            repo.finished_event(tx, final, draft=draft(tx, row["id"]))
        elif state == TaskState.INTERRUPTED:
            _mark_prior_approvals(tx, row["id"], epoch)
    return to_start


def _mark_prior_approvals(tx: Tx, task_id: str, epoch: str) -> None:
    """Stamp any AUTHORIZED approved action lacking an epoch from a prior runtime so resuming
    re-checks one-time approvals and revoked grants (§15)."""
    agent.mark_prior_approvals(tx, task_id, Execution.AUTHORIZED)


def _in_doubt(tx: Tx, task_id: str, epoch: str, *, cancelled: bool, task: TaskView) -> None:
    # A pending handoff (e.g. a password field for the person to fill in) intentionally leaves its
    # action STARTED while the task is WAITING_INPUT; restart must keep it waiting, not IN_DOUBT.
    handoff_action_id: str | None = None
    if not cancelled and TaskState(task["state"]) == TaskState.WAITING_INPUT:
        pending = agent.pending_input(tx, task_id)
        if pending is not None and pending["kind"] == "handoff":
            handoff_action_id = pending["action_id"]
    for action in agent.task_actions(tx, task_id):
        if Execution(action["execution"]) != Execution.STARTED or action["epoch"] == epoch:
            continue
        if action["id"] == handoff_action_id:
            continue
        if cancelled:
            mutating = (json.loads(action["effects"] or "{}")).get("mutates", "no") != "no"
            ledger.finish_action(tx, task, action, Execution.CANCELLED, "Stopped before it finished.", is_error=True,
                                 disposition=Disposition.UNKNOWN if mutating else Disposition.NONE)
        else:
            agent.update_action(tx, action["id"], Execution.IN_DOUBT)


def _reask_one_time_approvals(tx: Tx, task: TaskView) -> bool:
    asked = False
    for action in agent.task_actions(tx, task["id"]):
        if Execution(action["execution"]) != Execution.AUTHORIZED or not action["approval_id"]:
            continue
        approval = agent.get_approval(tx, action["approval_id"])
        if approval is not None and approval["scope"] in ("task", "always"):
            continue  # it came with a grant, which still holds
        ledger.reask(tx, task, action)
        asked = True
    return asked


def draft(tx: Tx, task_id: str) -> dict | None:
    turn = repo.latest_turn(tx, task_id)
    return None if turn is None else {"text": turn["draft_text"], "thinking": turn["draft_thinking"]}
