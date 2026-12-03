"""How a run ends when it doesn't end normally (§8.7, §15): stopped by the person, by a shutdown,
or by a failure. Whatever the model streamed so far is kept as the turn's draft."""

import json
from collections.abc import Callable
from dataclasses import dataclass

from mei.domain.states import TERMINAL, Disposition, Execution, TaskState
from mei.protocol import Envelope
from mei.memory.store import agent, repo
from mei.memory.store.db import Store, Tx

from mei.agent.runner import ledger
from mei.agent.context.streaming import Stream



@dataclass
class InFlight:
    """What a run is in the middle of: a model call's stream, or a started action."""

    stream: Stream | None = None
    action_id: str | None = None


def _close_in_flight(tx: Tx, task_id: str, flight: InFlight, to: Execution, observation: str) -> None:
    running = agent.get_action(tx, flight.action_id) if flight.action_id else None
    if running is not None and Execution(running["execution"]) == Execution.STARTED:
        task = repo.task_dict(repo.task(tx, task_id))
        mutating = (json.loads(running["effects"] or "{}")).get("mutates", "no") != "no"
        ledger.finish_action(tx, task, running, to, observation, is_error=True,
                             disposition=Disposition.UNKNOWN if mutating else Disposition.NONE)
    flight.action_id = None


def stopped(store: Store, publish: Callable[[list[Envelope]], None], task_id: str, flight: InFlight) -> None:
    """Cancelled: by the person (CANCEL_REQUESTED is stored first) or by a shutdown."""
    with store.tx() as tx:
        row = repo.get_task(tx, task_id)
        if row is None:
            return
        state = TaskState(row["state"])
        if state in TERMINAL:
            return
        draft = _draft(tx, flight)
        if state == TaskState.CANCEL_REQUESTED:
            _close_in_flight(tx, task_id, flight, Execution.CANCELLED, "Stopped by the person before it finished.")
            ledger.cancel_now(tx, task_id, draft=draft)
        else:
            # A shutdown. An action in flight stays STARTED; recovery treats it as in doubt (§15).
            final = repo.set_task_state(tx, task_id, TaskState.INTERRUPTED, error="Mei was restarting")
            repo.finished_event(tx, final, draft=draft)
    publish(tx.events)


def failed(store: Store, publish: Callable[[list[Envelope]], None], task_id: str, flight: InFlight,
           to: TaskState, error: str) -> None:
    with store.tx() as tx:
        row = repo.get_task(tx, task_id)
        if row is None:
            return
        state = TaskState(row["state"])
        if state in TERMINAL:
            return
        draft = _draft(tx, flight)
        if state == TaskState.CANCEL_REQUESTED:
            _close_in_flight(tx, task_id, flight, Execution.CANCELLED, "Stopped by the person before it finished.")
            ledger.cancel_now(tx, task_id, draft=draft)  # the person's stop wins over a failure
        else:
            if to in TERMINAL:
                _close_in_flight(tx, task_id, flight, Execution.FAILED, f"Task failed before this action completed: {error}")
            final = repo.set_task_state(tx, task_id, to, error=error)
            repo.finished_event(tx, final, draft=draft)
    publish(tx.events)


def _draft(tx: Tx, flight: InFlight) -> dict | None:
    stream = flight.stream
    if stream is None:
        return None
    repo.update_turn_draft(tx, stream.turn_id, stream.text, stream.thinking, stream.chunk)
    repo.finish_turn(tx, stream.turn_id, "lost")
    return {"text": stream.text, "thinking": stream.thinking}
