"""Memory as the engine uses it: the port the memory tools reach, recall into a task, the episode
written when a task ends, and the person's own edits (§17)."""

import json
from collections.abc import Callable

from mei.agent.context.assembler import memory_may_leave, ran_locally
from mei.protocol import Envelope
from mei.memory.store import memory as mem, repo
from mei.memory.store.db import Store
from mei.memory.store.views import MemoryView

RECALL_LIMIT = 8
EPISODE_LIMIT = 3


class StoreMemory:
    """The memory tools' port (capabilities.base.MemoryPort), over the store."""

    def __init__(self, store: Store, publish: Callable[[list[Envelope]], None]) -> None:
        self._store = store
        self._publish = publish

    def search(self, text: str, limit: int) -> list[MemoryView]:
        return [mem.memory_view(r) for r in mem.search(self._store, text, limit=limit)]

    def history(self, text: str, limit: int) -> list[dict]:
        return [dict(r) for r in mem.search_history(self._store, text, limit=limit)]

    def get(self, memory_id: str) -> MemoryView | None:
        """By id, or by the first 8 characters the tools show."""
        row = mem.get_memory(self._store, memory_id)
        if row is None and len(memory_id) >= 8:
            rows = mem.find_by_prefix(self._store, memory_id)
            row = rows[0] if len(rows) == 1 else None
        return mem.memory_view(row) if row is not None else None

    def archive(self, memory_id: str) -> MemoryView | None:
        with self._store.tx() as tx:
            if mem.get_memory(tx, memory_id) is None:
                return None
            view = mem.update_memory(tx, memory_id, status="archived")
        self._publish(tx.events)
        return view


def recall(store: Store, task, *, local_only_ok: bool) -> list[MemoryView]:
    """The memories a task's request brings up, remembered on the task so policy and later steps
    see the same set. `local_only_ok`: false for cloud models, which never see local-only memories."""
    request = " ".join(r["content"] for r in repo.task_user_messages(store, task["id"], task["input_message_id"]))
    found = [r for r in mem.recall(store, request, limit=RECALL_LIMIT) if local_only_ok or memory_may_leave(store, r)]
    ids = [r["id"] for r in found]  # what the request brought up: for policy, the person's words (§17.5)
    # Matching words alone find nothing for a question about the person in general (decision 0035: "Do you
    # know what I like?" against "I love Android", "What do you know about me?" against everything). The
    # places words leave are filled with what matters most anyway. Shown, not vouched for: only what the
    # request matched counts as the person's words.
    remaining = RECALL_LIMIT - len(found)
    if remaining > 0:
        candidates = mem.best_known(store, exclude=ids, limit=remaining if local_only_ok else max(remaining * 4, 64),
                                    local_only_ok=local_only_ok)
        found += [r for r in candidates if local_only_ok or memory_may_leave(store, r)][:remaining]
    previous = json.loads(task["recalled"])
    if set(ids) - set(previous):
        with store.tx() as tx:
            repo.set_task_recalled(tx, task["id"], list(dict.fromkeys(previous + ids)))
            mem.mark_used(tx, [i for i in ids if i not in previous])
    return [mem.memory_view(r) for r in found]


def episodes(store: Store, task, *, cloud: bool = False) -> list[dict]:
    """Earlier tasks like this one. For a cloud model, not those a local model answered (decision 0042)."""
    request = repo.require_message(store, task["input_message_id"])["content"]
    found = [dict(r) for r in mem.episodes(store, request, limit=EPISODE_LIMIT * 4 if cloud else EPISODE_LIMIT,
                                           exclude_conversation=task["conversation_id"])]
    local = ran_locally(store, [e["task_id"] for e in found]) if cloud else set()
    return [e for e in found if e["task_id"] not in local][:EPISODE_LIMIT]


def stated(store: Store, task) -> list[str]:
    """Texts of the user-stated memories this task recalled: for policy, words the person said (§17.5)."""
    ids = json.loads(task["recalled"])
    return mem.active_texts_by_ids(store, ids, provenance="user_stated")
