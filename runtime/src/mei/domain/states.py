"""Task and action state machines (architecture §7.2–§7.3). Pure leaf: zero internal imports."""

from enum import StrEnum


class TaskState(StrEnum):
    ACCEPTED = "ACCEPTED"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    WAITING_INPUT = "WAITING_INPUT"
    WAITING_RESOURCE = "WAITING_RESOURCE"
    VERIFYING = "VERIFYING"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    INTERRUPTED = "INTERRUPTED"
    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


TERMINAL = frozenset({TaskState.COMPLETED, TaskState.BLOCKED, TaskState.CANCELLED, TaskState.FAILED})
WAITING = frozenset({TaskState.WAITING_APPROVAL, TaskState.WAITING_INPUT, TaskState.WAITING_RESOURCE})

_ALLOWED: dict[TaskState, frozenset[TaskState]] = {
    TaskState.ACCEPTED: frozenset({TaskState.RUNNING, TaskState.CANCELLED}),
    TaskState.RUNNING: frozenset({*WAITING, TaskState.VERIFYING, TaskState.COMPLETED, TaskState.BLOCKED, TaskState.INTERRUPTED}),
    TaskState.WAITING_APPROVAL: frozenset({TaskState.RUNNING, TaskState.INTERRUPTED}),
    TaskState.WAITING_INPUT: frozenset({TaskState.RUNNING, TaskState.INTERRUPTED, TaskState.BLOCKED}),  # BLOCKED: "stop" at the step limit
    TaskState.WAITING_RESOURCE: frozenset({TaskState.RUNNING, TaskState.INTERRUPTED}),
    TaskState.VERIFYING: frozenset({TaskState.RUNNING, TaskState.COMPLETED, TaskState.BLOCKED, TaskState.INTERRUPTED}),
    TaskState.CANCEL_REQUESTED: frozenset({TaskState.CANCELLED}),
    TaskState.INTERRUPTED: frozenset({TaskState.RUNNING, TaskState.CANCELLED}),
}
# From any non-terminal state a task may be asked to stop or may fail outright.
for _state in TaskState:
    if _state not in TERMINAL and _state is not TaskState.CANCEL_REQUESTED:
        _ALLOWED[_state] = _ALLOWED.get(_state, frozenset()) | {TaskState.CANCEL_REQUESTED, TaskState.FAILED}
_ALLOWED[TaskState.CANCEL_REQUESTED] |= {TaskState.FAILED}


class InvalidTransition(ValueError):
    pass


def can_transition(frm: TaskState, to: TaskState) -> bool:
    return to in _ALLOWED.get(frm, frozenset())


def check_transition(frm: TaskState, to: TaskState) -> None:
    if not can_transition(frm, to):
        raise InvalidTransition(f"task cannot go from {frm} to {to}")


class Execution(StrEnum):
    """Whether an action ran (§7.3). Verification and effect disposition are separate fields."""

    PROPOSED = "PROPOSED"
    REJECTED = "REJECTED"  # its arguments didn't match the capability's schema
    POLICY_DENIED = "POLICY_DENIED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    DENIED = "DENIED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"  # its approval was overtaken by a steer or a cancel
    AUTHORIZED = "AUTHORIZED"
    SKIPPED = "SKIPPED"  # a steer or a cancel came before it started
    STARTED = "STARTED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    IN_DOUBT = "IN_DOUBT"  # the runtime was lost after it started; the world may or may not have changed
    ABANDONED = "ABANDONED"


class Verification(StrEnum):
    NOT_APPLICABLE = "not_applicable"
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    UNVERIFIABLE = "unverifiable"


class Disposition(StrEnum):
    NONE = "none"  # nothing changed
    CONFIRMED = "confirmed"
    REVERTED = "reverted"
    UNKNOWN = "unknown"


ACTION_TERMINAL = frozenset({Execution.REJECTED, Execution.POLICY_DENIED, Execution.DENIED, Execution.EXPIRED, Execution.SUPERSEDED, Execution.SKIPPED,
                             Execution.SUCCEEDED, Execution.FAILED, Execution.CANCELLED, Execution.ABANDONED})

_ACTION_ALLOWED: dict[Execution, frozenset[Execution]] = {
    Execution.PROPOSED: frozenset({Execution.REJECTED, Execution.POLICY_DENIED, Execution.AWAITING_APPROVAL, Execution.AUTHORIZED, Execution.SKIPPED}),
    Execution.AWAITING_APPROVAL: frozenset({Execution.AUTHORIZED, Execution.DENIED, Execution.EXPIRED, Execution.SUPERSEDED}),
    # Back to AWAITING_APPROVAL when a one-time approval doesn't survive a restart (§15), or (also
    # POLICY_DENIED) when the re-check just before it runs finds its target changed.
    Execution.AUTHORIZED: frozenset({Execution.STARTED, Execution.SKIPPED, Execution.AWAITING_APPROVAL, Execution.POLICY_DENIED}),
    Execution.STARTED: frozenset({Execution.SUCCEEDED, Execution.FAILED, Execution.CANCELLED, Execution.IN_DOUBT}),
    # An idempotent retry returns to the authorized path so current policy is checked before STARTED.
    Execution.IN_DOUBT: frozenset({Execution.SUCCEEDED, Execution.FAILED, Execution.ABANDONED, Execution.AUTHORIZED}),
}


def check_action_transition(frm: Execution, to: Execution) -> None:
    if to not in _ACTION_ALLOWED.get(frm, frozenset()):
        raise InvalidTransition(f"action cannot go from {frm} to {to}")
