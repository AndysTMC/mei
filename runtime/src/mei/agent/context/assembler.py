"""Context assembly (§8.3) and the disclosure filter (§13.5).

Earlier tasks in the conversation are collapsed to what was asked and answered, plus a line of
what Mei did; the current task is sent whole, with each batch's results right after the message
that made the calls (providers reject anything between them). Untrusted observations are wrapped
as data. File contents a cloud model may not see, by the person's Privacy setting, are withheld.
"""

import base64
import datetime
import json
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import msgspec

from mei.tools.base import Env
from mei.tools.registry import Registry
from mei.ops.logging import redact
from mei.protocol import Privacy, ProviderConfig
from mei.models.base import ChatTurn, ModelRequest, ProviderError, Replay, ToolCall
from mei.models.transport.http import is_loopback_url
from mei.models.providers.profiles import PROFILES, resolve_id
from mei.memory.store import agent, memory as mem, repo
from mei.memory.store.db import Store
from mei.memory.store.views import MemoryView

from mei.domain.constants import ContextLimits
from mei.agent.context import decide
from mei.agent.context import prompt

MAX_OBSERVATION_CHARS = ContextLimits.MAX_OBSERVATION_CHARS
# Existing text character caps, tool definitions included (decision 0037). These aren't a model's
# token capacity; per-model limits and image accounting need a separate design.
BUDGET_CHARS: dict[str, int] = dict(ContextLimits.BUDGET_CHARS)
KEEP_WHOLE = ContextLimits.KEEP_WHOLE  # the current task's newest tool results, never shortened
SHORTENED_CHARS = ContextLimits.SHORTENED_CHARS
SHORTENED_NOTE = "\n[… shortened so the request fits the model; run the tool again for the rest]"
MAX_PRIOR_ACTIONS_NOTED = ContextLimits.MAX_PRIOR_ACTIONS_NOTED
WITHHELD = ("[Withheld: the person's privacy choices keep this result on this computer. "
            "Tell them which information wasn't available.]")


def _ollama_cloud_model(model: str) -> bool:
    """Ollama proxies `:cloud` and `-cloud` models to Ollama's cloud even over a loopback URL."""
    name = model.strip().lower()
    if not name:
        return False
    if name.endswith((":cloud", "-cloud")):
        return True
    if ":" in name:
        tag = name.rsplit(":", 1)[1]
        return tag == "cloud" or tag.endswith("-cloud")
    return False


def is_cloud(cfg: ProviderConfig) -> bool:
    """Does this provider take data off the machine? Local and custom endpoints count as local only
    when their URL really points at this machine and the model itself runs on-device."""
    if cfg.id == "fake":
        return bool(cfg.options.get("cloud"))
    profile = PROFILES.get(cfg.id)
    if profile is None or profile.type == "cloud":
        return True
    if not is_loopback_url(cfg.url.strip() or profile.chat_url):
        return True
    return cfg.id == "ollama" and _ollama_cloud_model(cfg.model)


def metadata_is_local(meta_raw: object) -> bool:
    """For an assistant message without a task (e.g. a legacy import), decide whether its reply may
    have been produced on this computer. Unknown or missing metadata fails closed (counts as local)."""
    try:
        meta = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
    except ValueError:
        return True
    if not isinstance(meta, dict):
        return True
    raw_id = meta.get("id") or meta.get("providerId")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return True
    pid = resolve_id(raw_id)
    profile = PROFILES.get(pid) if pid else None
    if profile is None:
        return True
    if profile.type == "cloud":
        return False
    if profile.id == "ollama":
        model = meta.get("model")
        if isinstance(model, str) and _ollama_cloud_model(model):
            return False
    return True


def messages_ran_locally(store: Store, message_ids) -> bool:
    """True if any of these assistant messages came from a local model, has unknown origin, or is missing."""
    ids = tuple({m for m in message_ids if isinstance(m, str) and m})
    if not ids:
        return False
    rows = repo.messages_by_ids(store, ids)
    if len(rows) != len(ids):
        return True  # a missing/deleted source message fails closed
    with_task = [r["task_id"] for r in rows if r["task_id"]]
    if with_task and ran_locally(store, with_task):
        return True
    return any(metadata_is_local(r["metadata"]) for r in rows if not r["task_id"])


# What a cloud model gets in place of an earlier reply a model on this computer wrote (decision 0042).
LOCAL_REPLY = "[A reply from a model on this computer, kept off cloud models.]"


def ran_locally(store: Store, task_ids) -> set[str]:
    """Of these tasks, those a model on this computer ran (decision 0042): what it wrote may hold what
    it read under the person's privacy choices, so it stays off cloud models. A task whose provider
    can't be read counts as local."""
    ids = tuple({t for t in task_ids if t})
    if not ids:
        return set()
    rows = repo.tasks_by_ids(store, ids)
    local = set()
    for r in rows:
        try:
            if not is_cloud(msgspec.convert(json.loads(r["provider"]), ProviderConfig)):
                local.add(r["id"])
        except (ValueError, TypeError, msgspec.ValidationError):
            local.add(r["id"])
    return local


def memory_may_leave(store: Store, memory) -> bool:
    """May a cloud model see this memory? Not one marked local-only, nor one a model on this computer
    inferred (decision 0042): the person's own words, or ones they kept, go."""
    if memory["sensitivity"] == "local_only":
        return False
    return memory["provenance"] == "user_stated" or not ran_locally(store, [memory["source_task_id"]])


@dataclass(frozen=True)
class Inputs:
    store: Store
    env: Env
    registry: Registry
    privacy: Privacy
    provider: ProviderConfig
    now: datetime.datetime
    tools: bool = True
    memories: tuple[MemoryView | dict, ...] = ()  # recalled for this task (`mei/agent/context/memories.py`)
    episodes: tuple[dict, ...] = ()
    hidden_tools: frozenset[str] = frozenset()  # capability names not offered (memory turned off)


_EARLIER_PAGE = 100


def build(inputs: Inputs, task) -> ModelRequest:
    store = inputs.store
    plan = json.loads(task["plan"])
    input_row = repo.require_message(store, task["input_message_id"])
    input_ordinal = input_row["ordinal"]
    current_rows = repo.current_task_messages(store, task["conversation_id"], task["id"], input_ordinal)
    actions = {a["id"]: a for a in agent.task_actions(store, task["id"])}
    spoken = json.loads(input_row["metadata"] or "{}").get("source") == "voice"
    tools = inputs.registry.specs(inputs.env, without=inputs.hidden_tools) if inputs.tools else ()
    system = ChatTurn("system", prompt.system_prompt(inputs.env, inputs.now, plan, memories=inputs.memories,
                                                     episodes=inputs.episodes, spoken=spoken,
                                                     sees=any(t.name == "desktop_observe" for t in tools)))
    current = _current(inputs, task["id"], current_rows, actions)
    budget = BUDGET_CHARS["cloud" if is_cloud(inputs.provider) else "local"]
    # Reserve tool definitions and request wrapper as well, including tool names. This bounds the
    # serialized text/tool fields, not the provider's exact token or image capacity.
    room = budget - (len(json.dumps(asdict(ModelRequest([], tools)), ensure_ascii=False)) - 2)
    available = room - (_size(system) + sum(map(_size, current)))
    earlier_rows, omitted = _load_earlier_rows(store, task["conversation_id"], input_ordinal, available)
    earlier = _earlier(inputs, earlier_rows)
    if omitted > 0:
        # Match fit()'s whole-exchange boundary if pagination stopped before a leading assistant row.
        while earlier and earlier[0].role != "user":
            earlier.pop(0)
            omitted += 1
    return ModelRequest(fit(system, earlier, current, room, prior_omitted=omitted), tools=tools)


def _load_earlier_rows(store: Store, conversation_id: str, input_ordinal: int, available: int) -> tuple[list, int]:
    """Load only the tail of earlier visible turns that could fit in `available` characters."""
    total = repo.earlier_visible_count(store, conversation_id, input_ordinal)
    if total == 0 or available <= 0:
        return [], total
    collected: list = []
    acc_chars = 0
    cursor = input_ordinal
    while True:
        page = repo.earlier_visible_page(store, conversation_id, cursor, _EARLIER_PAGE)
        if not page:
            break
        done = False
        for row in page:
            collected.append(row)
            # Lower bound on _size(turn): every ChatTurn serializes its content plus JSON field overhead.
            acc_chars += len(row["content"]) + 40
            cursor = row["ordinal"]
            if acc_chars > available + 2048 and row["role"] == "user":
                done = True
                break
        if done or len(page) < _EARLIER_PAGE:
            break
    collected.reverse()
    return collected, total - len(collected)


def fit(system: ChatTurn, earlier: list[ChatTurn], current: list[ChatTurn], room: int, *,
        prior_omitted: int = 0) -> list[ChatTurn]:
    """Text/tool fields within `room` characters (decision 0037). The system prompt and the person's request stay
    whole. Earlier turns of the conversation go first, oldest first, and the model is told; then the current
    task's older tool results are shortened, the newest KEEP_WHOLE of them never."""
    need = _size(system) + sum(map(_size, current))
    kept = deque(earlier)
    prior_size = sum(map(_size, kept))

    def notice() -> str:
        left_out = prior_omitted + (len(earlier) - len(kept))
        return (f"<runtime_note>{left_out} earlier messages of this conversation "
                "are left out: the model can't hold them all.</runtime_note>\n") if left_out else ""

    def overflow() -> int:
        # The prefix is part of a JSON string: its escaped newlines also consume the cap.
        return need + prior_size + len(json.dumps(notice(), ensure_ascii=False)) - 2 - room

    while kept and overflow() > 0:
        prior_size -= _size(kept.popleft())
        while kept and kept[0].role != "user":  # whole exchanges: never an answer without its question
            prior_size -= _size(kept.popleft())
    current = list(current)
    tool_at = [i for i, t in enumerate(current) if t.role == "tool"]
    for i in tool_at[:-KEEP_WHOLE] if overflow() > 0 else ():
        turn = current[i]
        if len(turn.content) > SHORTENED_CHARS:
            content = turn.content[:SHORTENED_CHARS] + SHORTENED_NOTE
            current[i] = replace(turn, content=content)
            need -= _size(turn) - _size(current[i])
        if overflow() <= 0:
            break
    if overflow() > 0:
        raise ProviderError("This request exceeds Mei's current context budget. Start a new conversation or ask "
                            "for a smaller part. Your stored history has not been deleted.")
    if notice():
        turns = [*kept, *current]
        first = next((i for i, t in enumerate(turns) if t.role == "user"), None)
        if first is not None:
            turns[first] = replace(turns[first], content=notice() + turns[first].content)
        return [system, *turns]
    return [system, *kept, *current]


def _size(turn: ChatTurn) -> int:
    # Images aren't text tokens: charging their base64 length breaks ordinary screenshots. Keep
    # them intact; accurate image costs need model-specific accounting. Include signatures, replay
    # and JSON escaping. Two extra characters cover the array's brackets/separators per item.
    return len(json.dumps(asdict(replace(turn, images=())), ensure_ascii=False)) + 2


def _earlier(inputs: Inputs, rows: list) -> list[ChatTurn]:
    done = _done_by_task(inputs, {r["task_id"] for r in rows if r["task_id"]})
    cloud = is_cloud(inputs.provider)
    local = ran_locally(inputs.store, {r["task_id"] for r in rows if r["role"] == "assistant"}) if cloud else set()
    last_answer: dict[str, int] = {}
    for i, r in enumerate(rows):
        if r["role"] == "assistant" and not r["tool_calls"] and r["task_id"]:
            last_answer[r["task_id"]] = i
    turns = []
    for i, r in enumerate(rows):
        if r["role"] == "user":
            turns.append(_user_turn(r))
        elif r["role"] == "assistant" and not r["tool_calls"] and r["content"]:
            note = ""
            if r["task_id"] and last_answer.get(r["task_id"]) == i and done.get(r["task_id"]):
                note = "\n\n[What Mei did: " + "; ".join(done[r["task_id"]]) + "]"
            is_local = cloud and ((r["task_id"] in local) if r["task_id"] else metadata_is_local(r["metadata"]))
            turns.append(ChatTurn("assistant", (LOCAL_REPLY if is_local else r["content"]) + note))
    return turns


def _done_by_task(inputs: Inputs, task_ids: set[str]) -> dict[str, list[str]]:
    if not task_ids:
        return {}
    rows = agent.succeeded_actions_for_tasks(inputs.store, task_ids)
    done: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        result = json.loads(r["result"]) if r["result"] else {}
        summary = result.get("summary")
        if summary and len(done[r["task_id"]]) < MAX_PRIOR_ACTIONS_NOTED:
            # Derived context is subject to the same disclosure rules as the original observation,
            # including already-stored results and memories whose sensitivity changed since the action.
            done[r["task_id"]].append(redact(summary) if _may_send(inputs, r, result) else WITHHELD)
    return done


def _current(inputs: Inputs, task_id: str, rows: list, actions: dict) -> list[ChatTurn]:
    results = {r["action_id"]: r for r in rows if r["role"] == "tool"}
    by_batch: dict[str, list] = defaultdict(list)
    for a in actions.values():
        by_batch[a["batch_id"]].append(a)
    batch_of_message = agent.task_batches_by_message(inputs.store, task_id)
    # Only the latest picture goes to the model: one is enough to act on, and each costs many tokens.
    pictured = [a for a in actions.values() if (json.loads(a["result"] or "{}")).get("images")]
    latest_picture = max(pictured, key=lambda a: (a["created_at"], a["position"]))["id"] if pictured else None
    turns: list[ChatTurn] = []
    for r in rows:
        if r["role"] == "tool":
            continue  # placed right after the call that asked for it
        if r["role"] == "system":
            turns.append(ChatTurn("user", f"<runtime_note>{r['content']}</runtime_note>"))
        elif r["role"] == "user":
            turns.append(_user_turn(r))
        elif r["role"] == "assistant":
            calls = [ToolCall(c["id"], c["name"], c["arguments"], c.get("signature", "")) for c in
                     json.loads(r["tool_calls"] or "[]")]
            replay = json.loads(r["replay"]) if r["replay"] else None
            turns.append(ChatTurn("assistant", r["content"], tool_calls=tuple(calls),
                                  replay=Replay(replay["format"], replay["data"]) if replay else None))
            batch_id = batch_of_message.get(r["id"])
            for action in sorted(by_batch.get(batch_id, []) if batch_id else [], key=lambda a: a["position"]):
                message = results.get(action["id"])
                if message is not None:
                    turns.append(_tool_turn(inputs, action, message, picture=action["id"] == latest_picture))
    return turns


def attachment_of(message) -> dict | None:
    """What the person attached to this message ("Ask about this", or a drop on Mei), if anything."""
    return json.loads(message["metadata"] or "{}").get("attachment")


def _user_turn(message) -> ChatTurn:
    """The person's words, then what they attached: text marked as content others wrote, dropped
    files by their paths (the person chose them; what they hold is read like any file)."""
    attachment = attachment_of(message)
    if not attachment:
        return ChatTurn("user", message["content"])
    kind = attachment.get("kind", "selection")
    if kind == "files":
        # One JSON string per line, so a name with quotes or a line break still reads back exactly. Not
        # redacted: the model needs the very path to open the file, and the policy judges that path.
        body = "\n".join(json.dumps(p, ensure_ascii=False) for p in attachment.get("paths", []))
        return ChatTurn("user", f'{message["content"]}\n\n<attachment kind="files">\n{_unclosable(body)}\n</attachment>')
    named = (("app", attachment.get("app_id", "").removesuffix(".desktop")), ("window", attachment.get("window_title", "")))
    attrs = "".join(f' {name}="{_attr(value)}"' for name, value in named if value)
    block = f'<attachment kind="{kind}"{attrs} trust="untrusted">\n{_unclosable(attachment.get("text", ""))}\n</attachment>'
    return ChatTurn("user", f"{message['content']}\n\n{redact(block)}")


def _unclosable(body: str) -> str:
    """What others wrote can't close its own wrapper."""
    return body.replace("</attachment>", "</attachment_>")


def _attr(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def _pictures(result: dict) -> tuple[str, ...]:
    """A result's pictures as base64, read back from the conversation's artifacts (gone: none)."""
    out = []
    for path in result.get("images", []):
        try:
            out.append(base64.b64encode(Path(path).read_bytes()).decode())
        except OSError:
            continue
    return tuple(out)


def _tool_turn(inputs: Inputs, action, message, *, picture: bool = False) -> ChatTurn:
    result = json.loads(action["result"]) if action["result"] else {}
    meta = json.loads(message["metadata"])
    content = message["content"]
    allowed = _may_send(inputs, action, result)
    if not allowed:
        content = WITHHELD
    elif result.get("trust") == "untrusted":
        source = " ".join([action["capability"] or action["tool"],
                           *[inputs.env.show(s) for s in result.get("sources", [])]])
        body = content.replace("</observation>", "</observation_>")  # content can't close its own wrapper
        content = f'<observation source="{_attr(source)}" trust="untrusted">\n{body}\n</observation>'
    images = _pictures(result) if picture and allowed else ()
    return ChatTurn("tool", redact(content)[:MAX_OBSERVATION_CHARS], tool_call_id=action["call_id"],
                    name=action["tool"], is_error=bool(meta.get("is_error")), images=images)


def _field(row, key: str):
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _is_sensitive_read(inputs: Inputs, action, result: dict, resources: list) -> bool:
    """True if this saved observation came from a sensitive/denied resource or decision."""
    if result.get("sensitive") is True or _field(action, "decision_reason") == "sensitive":
        return True
    rules = inputs.env.rules
    for r in resources:
        if isinstance(r, dict) and r.get("kind") == "path":
            val = r.get("value")
            if isinstance(val, str) and val and (rules.sensitive(Path(val)) or rules.denied(Path(val))):
                return True
    sources = result.get("sources")
    if isinstance(sources, list):
        for s in sources:
            if isinstance(s, str) and s and (rules.sensitive(Path(s)) or rules.denied(Path(s))):
                return True
    return False


def _workspace_only_run(action, resources: list) -> bool:
    """True for a sandboxed `shell.run` that mounted no host folders (only the conversation workspace)."""
    return (
        _field(action, "capability") == "shell.run"
        and bool(resources)
        and all(isinstance(r, dict) and r.get("role") == "workspace" for r in resources)
    )


def _approved_for_cloud_provider(inputs: Inputs, action) -> bool:
    if not action["approval_id"]:
        return False
    approval = agent.get_approval(inputs.store, action["approval_id"])
    return (
        approval is not None
        and approval["state"] == "allowed"
        and decide.approval_discloses_content(json.loads(approval["card"]), provider_id=inputs.provider.id)
    )


def _may_send(inputs: Inputs, action, result: dict) -> bool:
    if not is_cloud(inputs.provider):
        return True
    quoted = result.get("from_tasks")
    quoted_msgs = result.get("from_messages")
    if quoted is None and quoted_msgs is None and action["capability"] == "history.search":
        return False  # from before searches said whose replies they quote
    if quoted and ran_locally(inputs.store, quoted):
        return False
    if quoted_msgs is not None:
        if not isinstance(quoted_msgs, list) or any(not isinstance(m, str) for m in quoted_msgs):
            return False
        if messages_ran_locally(inputs.store, quoted_msgs):
            return False
    memory_ids = result.get("memory_ids")
    resources = json.loads(action["resources"] or "[]")
    judged_memories = [r["value"] for r in resources if r.get("kind") == "memory"]
    if memory_ids is None:
        # Save/forget results from before provenance was recorded already carry an id. Old searches
        # cannot vouch for which memories they quoted; keep those untracked results off cloud models.
        memory_id = result.get("memory_id") or (result.get("undo") or {}).get("memory_id")
        if memory_id or judged_memories:
            memory_ids = [memory_id] if memory_id else []
        elif result.get("data_class") == "memory":
            return False
    if memory_ids is not None:
        if not isinstance(memory_ids, list) or any(not isinstance(i, str) for i in memory_ids):
            return False
        for memory_id in set(memory_ids + judged_memories):
            row = mem.get_memory_disclosure(inputs.store, memory_id)
            if row is None or not memory_may_leave(inputs.store, row):
                return False  # deleted, local-only, or a local model's: an old summary cannot override that
    if result.get("data_class") not in ("file_content", "clipboard"):
        return True
    choice = inputs.privacy.cloud_files
    if choice == "never":
        return False
    raw_sources = result.get("sources")
    sources: list[str] = (
        [s for s in raw_sources if isinstance(s, str) and s]
        if isinstance(raw_sources, list) and all(isinstance(s, str) and bool(s) for s in raw_sources)
        else []
    )
    # Sensitive reads always keep their explicit destination-scoped approval floor regardless of
    # cloud_files="always", pointed anchors, or standing grants (SEC-101).
    if _is_sensitive_read(inputs, action, result, resources):
        return _approved_for_cloud_provider(inputs, action)
    # Untracked file content without source paths cannot prove it isn't sensitive; only an explicit
    # destination-scoped content approval for this provider (or a workspace-only shell run) may pass.
    if result.get("data_class") == "file_content" and not sources:
        if _workspace_only_run(action, resources):
            return True
        return _approved_for_cloud_provider(inputs, action)
    if choice == "always":
        return True
    # Under "pointed", only an approval card that explicitly disclosed cloud transfer (or a grant
    # created from such a card) authorizes sending unpointed read content to a cloud provider (SEC-01).
    if _approved_for_cloud_provider(inputs, action):
        return True
    if not action["approval_id"] and action["grant_id"]:
        grant = agent.get_grant(inputs.store, action["grant_id"])
        if (grant is not None and grant["revoked_at"] is None
                and agent.grant_disclosure(inputs.store, grant).allows_model_content(inputs.provider.id)):
            return True
    if not sources:
        return result.get("data_class") == "clipboard" and any(
            isinstance(r, dict) and r.get("value") == "clipboard" and r.get("provenance") == "user"
            for r in resources
        )
    anchored = {Path(r["value"]) for r in resources if isinstance(r, dict) and r.get("provenance") == "user" and r.get("value")}
    return all(Path(s) in anchored or any(a in Path(s).parents for a in anchored) for s in sources)
