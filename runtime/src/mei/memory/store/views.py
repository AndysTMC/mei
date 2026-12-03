"""Typed view dictionaries returned by `mei.memory.store` projections and serialized over IPC."""

from typing import NotRequired, TypedDict


class ConversationView(TypedDict):
    id: str
    title: str
    created_at: int
    updated_at: int
    active: NotRequired[str | None]


class MessageView(TypedDict):
    id: str
    conversation_id: str
    task_id: str | None
    role: str
    content: str
    thinking: str | None
    metadata: dict
    created_at: int


class TaskView(TypedDict):
    id: str
    conversation_id: str
    state: str
    input_message_id: str
    error: str | None
    created_at: int
    updated_at: int
    mode: str
    plan: dict
    outcome: dict | None
    draft: NotRequired[dict]
    actions: NotRequired[list["ActionView"]]
    approval: NotRequired["ApprovalView | None"]
    input_request: NotRequired["InputRequestView | None"]


class ActionView(TypedDict):
    id: str
    task_id: str
    batch_id: str
    message_id: str
    position: int
    tool: str
    capability: str | None
    description: str
    execution: str
    verification: str
    disposition: str
    decision: str | None
    decision_reason: str | None
    error: str | None
    summary: str
    effects: dict | None
    resources: list
    undo_recorded: bool
    pictures: int
    created_at: int
    finished_at: int | None


class ApprovalView(TypedDict):
    id: str
    task_id: str
    action_id: str
    state: str
    card: dict
    created_at: int


class InputRequestView(TypedDict):
    id: str
    task_id: str
    action_id: str | None
    kind: str
    spec: dict
    state: str
    created_at: int


class GrantView(TypedDict):
    id: str
    task_id: str | None
    capability: str
    rules: list
    description: str
    created_at: int


class MemoryView(TypedDict):
    id: str
    kind: str
    text: str
    provenance: str
    status: str
    sensitivity: str
    pinned: bool
    source_task_id: str | None
    source_conversation_id: str | None
    use_count: int
    created_at: int
    updated_at: int
    last_used_at: int | None
