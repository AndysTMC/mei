"""The agent loop (§8.2): model → decide → act → record, until the task waits or ends.

Waiting is a stored state, not a coroutine: an approval, a question, or a restart ends the run, and
the next run finds the open batch and continues at its cursor. The model is called again only once
every action of a batch has a terminal state and a durable result (invariant 3), and it never sees
an observation before that observation is stored (invariant 5).
"""

import asyncio
import datetime
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import msgspec

from mei.ops.runtime import need
from mei.tools.base import CONTENT_CLASSES, ActionContext, Capability, Env
from mei.tools.registry import Registry
from mei.domain.constants import TaskLimits
from mei.domain.states import ACTION_TERMINAL, TERMINAL, Disposition, Execution, TaskState
from mei.ops.logging import bind_log_context, redact
from mei.guardrails.engine import Decision
from mei.protocol import Envelope, ProviderConfig
from mei.models.base import IncompleteResponse, Provider, ProviderError
from mei.models.factory import label_of
from mei.tools.builtin.catalog import COMPUTER_TOOLS, MEMORY_TOOLS
from mei.memory.store import agent, repo
from mei.memory.store import memory as mem
from mei.memory.store.db import Store
from mei.memory.store.views import MemoryView

from mei.agent.context import assembler as context
from mei.agent.context import decide
from mei.agent.context import ending
from mei.agent.runner import finish
from mei.agent.runner import ledger
from mei.agent.runner.executor import ActionExecutor
from mei.agent.context import memories
from mei.agent.context import remember
from mei.agent.context.ending import InFlight
from mei.agent.context.streaming import CALL_TIMEOUT_S, Reply, Stream, Streamer

log = logging.getLogger("mei.loop")
BUSY_POLL_S = 1.0
PAUSED_BY_PERSON = "Paused by you"
MORE_CALLS = TaskLimits.MORE_CALLS
MORE_TIME_MS = TaskLimits.MORE_TIME_MS
REPEAT_TEXT = ("Refused: you've already made this exact call twice. Don't repeat it; reconsider the approach, "
               "or ask the person with ask_user.")


class Crash(BaseException):
    """Test hook: the runtime dies at a named boundary (not an Exception, so nothing catches it)."""


class Slot:
    """Tracks one engine concurrency permit so a durably parked wait (WAITING_RESOURCE) can yield
    capacity cleanly and reacquire it fairly without ever double-releasing on cancellation."""

    def __init__(self, sem: asyncio.Semaphore) -> None:
        self._sem = sem
        self._held = False

    async def acquire(self) -> None:
        if not self._held:
            await self._sem.acquire()
            self._held = True

    def release(self) -> None:
        if self._held:
            self._held = False
            self._sem.release()


@dataclass
class Deps:
    store: Store
    publish: Callable[[list[Envelope]], None]
    streamer: Streamer
    make_provider: Callable[[ProviderConfig], Awaitable[Provider]]
    registry: Registry
    env: Env
    boundary: Callable[[str], None] = field(default=lambda _name: None)
    now: Callable[[], datetime.datetime] = field(default=lambda: datetime.datetime.now(datetime.UTC))
    # Tasks the person paused (the work page's Pause): no further act until Resume. In memory only:
    # a restart interrupts the task anyway.
    held: set[str] = field(default_factory=set)


class TaskLoop:
    def __init__(self, deps: Deps) -> None:
        self.d = deps
        self._executor = ActionExecutor(deps)

    async def run(self, task_id: str, slot: Slot | None = None) -> None:
        """Drive a RUNNING task until it waits or ends. Re-raises CancelledError after settling."""
        flight = InFlight()
        with bind_log_context(task_id=task_id):
            try:
                await self._drive(task_id, flight, slot)
            except asyncio.CancelledError:
                ending.stopped(self.d.store, self.d.publish, task_id, flight)
                raise
            except IncompleteResponse as e:  # cut off: keep it and let them resume
                ending.failed(self.d.store, self.d.publish, task_id, flight, TaskState.INTERRUPTED, redact(str(e)))
            except ProviderError as e:
                ending.failed(self.d.store, self.d.publish, task_id, flight, TaskState.FAILED, redact(str(e)))
            except TimeoutError:
                ending.failed(self.d.store, self.d.publish, task_id, flight, TaskState.FAILED,
                              f"no complete reply within {int(CALL_TIMEOUT_S)} s")
            except Exception:
                log.exception("task failed", extra={"task_id": task_id})
                ending.failed(self.d.store, self.d.publish, task_id, flight, TaskState.FAILED,
                              "internal error (see the Mei runtime log)")

    async def _drive(self, task_id: str, flight: InFlight, slot: Slot | None = None) -> None:
        while True:
            task = repo.task(self.d.store, task_id)
            if TaskState(task["state"]) != TaskState.RUNNING:
                return
            with bind_log_context(conversation_id=task["conversation_id"], task_id=task_id):
                batch = agent.open_batch(self.d.store, task_id)
                if batch is not None:
                    if not await self._run_batch(task, batch, flight, slot):
                        return
                    continue
                if self._ask_to_continue(task):
                    return
                await self._model_step(task, flight)

    # ── Model ───────────────────────────────────────────────────────────────

    async def _model_step(self, task, flight: InFlight) -> None:
        store = self.d.store
        cfg = msgspec.convert(json.loads(task["provider"]), ProviderConfig)
        seen = ledger.last_ordinal(store, task["conversation_id"])

        def build_request():
            nonlocal seen
            current_task = repo.task(store, task["id"])
            _revision, config = repo.get_config(store)
            seen = ledger.last_ordinal(store, current_task["conversation_id"])
            recalled: list[MemoryView] = []
            earlier: list[dict] = []
            if config.memory.enabled:
                recalled = memories.recall(store, current_task, local_only_ok=not context.is_cloud(cfg))
                earlier = memories.episodes(store, current_task, cloud=context.is_cloud(cfg))
            return context.build(context.Inputs(
                store, self.d.env, self.d.registry, config.privacy, cfg, self.d.now(), memories=tuple(recalled),
                episodes=tuple(earlier), hidden_tools=hidden_tools(config)), current_task)

        label = {"id": cfg.id, "label": label_of(cfg), "model": cfg.model}
        with store.tx() as tx:
            turn = repo.begin_turn(tx, task["id"], store.epoch, label)
        self.d.publish(tx.events)
        with bind_log_context(turn_id=turn["id"]):
            flight.stream = Stream(task["conversation_id"], task["id"], turn["id"], turn["message_id"])
            # Resolve provider (e.g. async keyring lookup) BEFORE building privacy-filtered context (SEC-02).
            provider = await self.d.make_provider(cfg)
            self.d.boundary("model_call")
            reply = await self.d.streamer.call(provider, build_request, flight.stream)
            self._commit_reply(task, turn, reply, label, seen)
            flight.stream = None
            self.d.boundary("reply_committed")

    def _commit_reply(self, task, turn: dict, reply: Reply, label: dict, seen: int) -> None:
        store = self.d.store
        metadata = {**label, "duration_ms": reply.duration_ms}
        if reply.usage is not None:
            metadata["tokens"] = {"input": reply.usage.input_tokens, "output": reply.usage.output_tokens}
        if reply.tools_dropped:
            metadata["tools_dropped"] = True
        if reply.cut:
            metadata["cut"] = reply.cut  # shown with the reply: it isn't the whole answer (decision 0032)
        # REL-04: never enqueue tool calls from a length/filter-truncated response or incomplete assembly.
        valid_calls = (
            [] if (reply.cut in ("length", "filtered") or not reply.calls_complete)
            else [c for c in reply.calls if c.complete]
        )
        calls = [
            {"id": c.id, "name": c.name, "arguments": self._executor.scrub_proposed_call_args(c.name, c.arguments),
             "signature": c.signature}
            for c in valid_calls
        ]
        replay = {"format": reply.replay.format, "data": reply.replay.data} if reply.replay else None
        taskd = repo.task_dict(task)
        with store.tx() as tx:
            message = repo.add_message(tx, task["conversation_id"], "assistant", reply.text, task_id=task["id"],
                                       thinking=reply.thinking or None, metadata=metadata,
                                       message_id=turn["message_id"], tool_calls=calls or None, replay=replay)
            repo.finish_turn(tx, turn["id"], "done")
            repo.record_model_call(tx, task["id"], reply.duration_ms)
            if calls:
                agent.create_batch(tx, taskd, message["id"], calls, seen)
            elif ledger.steer_pending(tx, task["id"], seen):
                pass  # the person wrote while the model answered: go round again with their message
            elif not ledger.mutated(tx, task["id"]):
                final = repo.set_task_state(tx, task["id"], TaskState.COMPLETED)  # an answer: no outcome to claim
                repo.finished_event(tx, final)
            elif task["nudges"] == 0:
                repo.add_message(tx, task["conversation_id"], "system", finish.NUDGE, task_id=task["id"])
                repo.increment_task_counter(tx, task["id"], "nudges")
            else:
                checked = [finish.Checked(i, c.get("text", ""), c.get("check"), None)
                           for i, c in enumerate(json.loads(task["plan"]).get("criteria") or [])]
                finish.complete(tx, taskd, finish.outcome(checked, None, note="the model didn't report against "
                                                                               "its criteria"), text="")
        self.d.publish(tx.events)

    def _ask_to_continue(self, task, *, steps: bool = True) -> bool:
        """Over the task's allowance of steps or working time: ask whether to go on. In a batch only the
        time counts (`steps` False): the step that made the batch was within its allowance."""
        over_calls = steps and task["model_calls"] >= task["call_budget"]
        if not over_calls and task["active_ms"] < task["time_budget_ms"]:
            return False
        question = (f"Mei has taken {task['model_calls']} steps on this task. Keep going?" if over_calls else
                    f"Mei has worked on this for {task['active_ms'] // 60000} minutes. Keep going?")
        with self.d.store.tx() as tx:
            agent.create_input_request(tx, repo.task_dict(task), "continue",
                                       {"question": question, "choices": ["Keep going", "Stop"], "fields": []})
            repo.set_task_state(tx, task["id"], TaskState.WAITING_INPUT)
        self.d.publish(tx.events)
        return True

    # ── Batches ─────────────────────────────────────────────────────────────

    async def _run_batch(self, task, batch, flight: InFlight, slot: Slot | None = None) -> bool:
        """Work through the batch from its cursor. False: the task now waits or has ended."""
        store = self.d.store
        for position in range(batch["cursor"], batch["size"]):
            task = repo.task(store, task["id"])
            if TaskState(task["state"]) != TaskState.RUNNING:
                return False
            action = agent.batch_action_at(store, batch["id"], position)
            state = Execution(action["execution"])
            if state in ACTION_TERMINAL:
                continue
            if state in (Execution.PROPOSED, Execution.AUTHORIZED) and ledger.steer_pending(store, task["id"], batch["seen_ordinal"]):
                with store.tx() as tx:
                    ledger.skip_rest(tx, repo.task_dict(task), batch["id"], "the person sent a new message first")
                self.d.publish(tx.events)
                return True
            # Each action starts within the working-time allowance, not only the batch: the cursor
            # stays here, and "Keep going" carries on from it.
            if state in (Execution.PROPOSED, Execution.AUTHORIZED) and self._ask_to_continue(task, steps=False):
                return False
            if state == Execution.PROPOSED:
                state = self._decide(task, batch, action)
            if state == Execution.AWAITING_APPROVAL:
                return False
            if state == Execution.IN_DOUBT:
                if not await self._executor.settle_in_doubt(
                    task, batch, need(agent.get_action(store, action["id"])), flight,
                    on_meta=self._meta, on_authorized=self._authorized, slot=slot,
                ):
                    return False
                continue
            if state == Execution.AUTHORIZED and not await self._authorized(
                    task, batch, need(agent.get_action(store, action["id"])), flight, slot):
                return False
            if state == Execution.STARTED:
                raise RuntimeError(f"action {action['id']} is unexpectedly STARTED in running batch")
        return True

    def _own_messages(self, task) -> list:
        """The person's messages in this task: its request and any steers, not earlier tasks."""
        return repo.task_user_messages(self.d.store, task["id"], task["input_message_id"])

    def _own_words(self, task) -> list[str]:
        return [r["content"] for r in self._own_messages(task)]

    def _seen(self, task) -> decide.Seen:
        """The person's words in this task, what they told Mei to remember that this task recalled
        (§17.5), and what Mei has read in it. What they attached is content others wrote (§18.4); files
        they dropped on Mei they named (0027)."""
        own = self._own_messages(task)
        texts = [r["content"] for r in own] + memories.stated(self.d.store, task)
        rows = agent.task_observations(self.d.store, task["id"])
        attached = [a for a in map(context.attachment_of, own) if a]
        content = [a.get("text", "") for a in attached]
        other = [a.get("window_title", "") for a in attached]
        pointed = tuple(Path(p) for a in attached if a.get("kind") == "files" for p in a.get("paths", []))
        for r in rows:
            result = json.loads(r["result"])
            if result.get("trust") == "untrusted":
                (content if result.get("data_class") in CONTENT_CLASSES else other).append(r["content"])
        return decide.Seen(texts, content, other, workspace=self.d.env.workspace(task["conversation_id"]),
                           pointed=pointed)

    def _proposal(self, task, action) -> decide.Proposal:
        cfg = msgspec.convert(json.loads(task["provider"]), ProviderConfig)
        _revision, config = repo.get_config(self.d.store)
        cap = self.d.registry.by_wire(action["tool"])
        if cap is not None and cap.name in hidden_tools(config):  # offered or not, a turned-off tool doesn't run
            raise decide.Refused(f"{action['tool']} is turned off in Mei's Settings.")
        proposal = decide.prepare(self.d.registry, self.d.env, action, self._seen(task))
        return decide.for_provider(proposal, cloud=context.is_cloud(cfg), cloud_files=config.privacy.cloud_files,
                                   provider_id=cfg.id)

    def _decide(self, task, batch, action) -> Execution:
        store, env = self.d.store, self.d.env
        taskd = repo.task_dict(task)
        why = repo.require_message(store, batch["message_id"])["content"]
        try:
            proposal = self._proposal(task, action)
        except decide.Refused as e:
            with store.tx() as tx:
                ledger.finish_action(tx, taskd, action, Execution.REJECTED, str(e), is_error=True, error=str(e)[:500])
            self.d.publish(tx.events)
            return Execution.REJECTED
        fields = {"capability": proposal.cap.name, "version": proposal.cap.version, "params": proposal.canonical,
                  "params_hash": proposal.params_hash, **_judged_fields(proposal),
                  "reason": why[:decide.MAX_REASON_CHARS]}
        if not proposal.cap.meta and decide.repeated(store, task["id"], action["id"], proposal.cap.name,
                                                     proposal.params_hash):
            return self._refuse_repeat(task, batch, action, fields)
        _revision, config = repo.get_config(store)
        d = decide.judge(store, env, task, proposal, config.approvals.preset, config.computer)
        fields |= {"decision": d.decision, "decision_reason": d.reason, "policy_version": d.version,
                   "grant_id": d.grant_id}
        with store.tx() as tx:
            if d.decision == "allow":
                agent.update_action(tx, action["id"], Execution.AUTHORIZED, **fields)
            elif d.decision == "deny":
                ledger.finish_action(tx, taskd, action, Execution.POLICY_DENIED, decide.refusal_text(d), is_error=True,
                                     error=d.reason, **fields)
            else:
                agent.update_action(tx, action["id"], Execution.AWAITING_APPROVAL, **fields)
                ledger.request_approval(tx, taskd, action["id"], proposal.params_hash, self._card(task, proposal, d, why))
        self.d.publish(tx.events)
        self.d.boundary("decided")
        return {"allow": Execution.AUTHORIZED, "deny": Execution.POLICY_DENIED}.get(d.decision, Execution.AWAITING_APPROVAL)

    def _refuse_repeat(self, task, batch, action, fields: dict) -> Execution:
        taskd = repo.task_dict(task)
        with self.d.store.tx() as tx:
            ledger.finish_action(tx, taskd, action, Execution.REJECTED, REPEAT_TEXT, is_error=True, error="repeated", **fields)
            repo.increment_task_counter(tx, task["id"], "guard_trips")
            if task["guard_trips"] + 1 >= 2:  # the second trip ends the task (§8.2)
                ledger.skip_rest(tx, taskd, batch["id"], "Mei stopped the task")
                final = repo.set_task_state(tx, task["id"], TaskState.BLOCKED,
                                            error="I kept repeating the same step.")
                repo.finished_event(tx, final)
        self.d.publish(tx.events)
        return Execution.REJECTED

    def _card(self, task, proposal: decide.Proposal, d, why: str) -> dict:
        cfg = msgspec.convert(json.loads(task["provider"]), ProviderConfig)
        _revision, config = repo.get_config(self.d.store)
        return decide.card(self.d.env, proposal, d, why=why, read_from=self._read_from(task["id"]),
                           provider_label=label_of(cfg), cloud=context.is_cloud(cfg),
                           cloud_files=config.privacy.cloud_files, provider_id=cfg.id)

    def _recheck(self, task, action) -> bool:
        """Just before it runs, judge it again as things are now (decision 0031, SEC-01). A symlink
        swapped while the card was up, or a privacy setting that expands local consent to cloud
        disclosure, must re-ask with a fresh card. Fails closed: what can't be judged doesn't run."""
        taskd = repo.task_dict(task)
        try:
            proposal = self._proposal(task, action)
        except decide.Refused as e:  # turned off since, or what it names is gone
            with self.d.store.tx() as tx:
                ledger.finish_action(tx, taskd, action, Execution.POLICY_DENIED, str(e), is_error=True, error=str(e)[:500])
            self.d.publish(tx.events)
            return False
        cfg = msgspec.convert(json.loads(task["provider"]), ProviderConfig)
        _revision, config = repo.get_config(self.d.store)
        d = decide.judge(self.d.store, self.d.env, task, proposal, config.approvals.preset, config.computer)
        same_subjects = [msgspec.to_builtins(s) for s in proposal.subjects] == json.loads(action["resources"])
        old_effects = json.loads(action["effects"] or "{}")
        new_effects = msgspec.to_builtins(proposal.effects)
        # Allow effects unchanged, or strictly narrowed from off_machine -> none (e.g. Pointed -> Never).
        effects_ok = new_effects == old_effects or (
            {**new_effects, "disclosure": old_effects.get("disclosure")} == old_effects
            and new_effects.get("disclosure") == "none"
        )
        approved_card: dict | None = None
        if action["approval_id"]:
            approval = agent.get_approval(self.d.store, action["approval_id"])
            approved_card = json.loads(approval["card"]) if approval is not None else None
        current_disc = decide.disclosure_meta(
            proposal, provider_id=cfg.id, provider_label=label_of(cfg),
            cloud=context.is_cloud(cfg), cloud_files=config.privacy.cloud_files,
        )
        expanded = bool(action["approval_id"]) and decide.disclosure_expands(approved_card, current_disc)
        same = same_subjects and effects_ok and not expanded
        if same and (d.decision == "allow" or (action["approval_id"] and d.decision == "ask")):
            if new_effects != old_effects:
                fields = _judged_fields(proposal)
                with self.d.store.tx() as tx:
                    agent.set_action_proposal(tx, action["id"], fields["resources"], fields["effects"], fields["description"])
                self.d.publish(tx.events)
            return True  # still allowed, or the person approved this (or a stricter local subset)
        with self.d.store.tx() as tx:
            fields = {**_judged_fields(proposal), "decision": d.decision, "decision_reason": d.reason}
            if d.decision == "deny":
                ledger.finish_action(tx, taskd, action, Execution.POLICY_DENIED, decide.refusal_text(d), is_error=True,
                                     error=d.reason, **fields)
            elif d.decision == "ask" or action["approval_id"]:  # what was approved isn't what it would touch/disclose now
                reason = "disclosure" if expanded else "needs_approval"
                ask_decision = d if d.decision == "ask" else Decision("ask", reason, scopes=("once",),
                                                                      default_scope="once")
                ledger.reask(tx, taskd, action, card=self._card(task, proposal, ask_decision, action["reason"]), **fields)
            else:
                agent.set_action_proposal(tx, action["id"], fields["resources"], fields["effects"], fields["description"])
        self.d.publish(tx.events)
        return d.decision == "allow" and not action["approval_id"]

    def _read_from(self, task_id: str) -> list[str]:
        rows = agent.succeeded_action_results(self.d.store, task_id)
        sources: list[str] = []
        for r in rows:
            sources += json.loads(r["result"]).get("sources", []) if r["result"] else []
        return list(dict.fromkeys(sources))

    # ── Acting ──────────────────────────────────────────────────────────────

    async def _authorized(self, task, batch, action, flight: InFlight, slot: Slot | None = None) -> bool:
        cap = need(self.d.registry.get(action["capability"]))
        params = self.d.registry.decode(cap, action["params"])
        if cap.meta:
            return await self._meta(task, action, cap, params, flight)
        if action["approval_id"]:  # invariants 2 and 10: the approval must still match these exact params
            approval = agent.get_approval(self.d.store, action["approval_id"])
            recovered = not action["epoch"] or action["epoch"] != self.d.store.epoch
            expires = approval is not None and recovered and (approval["scope"] == "once" or not any(
                g["approval_id"] == approval["id"] for g in agent.active_grants(self.d.store, task["id"])))
            if approval is None or approval["state"] != "allowed" \
                    or approval["params_hash"] != action["params_hash"] or expires:
                with self.d.store.tx() as tx:
                    ledger.reask(tx, repo.task_dict(task), action)
                self.d.publish(tx.events)
                return False
        elif action["decision"] != "allow":
            raise RuntimeError(f"action {action['id']} is authorized without a decision")
        while True:
            if not await self._until_free(task, cap, params, slot):
                return False
            # Revalidate steering after any asynchronous wait before starting the action (ADR 0007).
            if ledger.steer_pending(self.d.store, task["id"], batch["seen_ordinal"]):
                with self.d.store.tx() as tx:
                    ledger.skip_rest(tx, repo.task_dict(repo.task(self.d.store, task["id"])), batch["id"],
                                     "the person sent a new message first")
                self.d.publish(tx.events)
                return True
            # Judged again after any wait for the person, right before it runs.
            if not self._recheck(task, action):
                return TaskState(repo.task(self.d.store, task["id"])["state"]) == TaskState.RUNNING  # denied: go on; asked: wait
            if task["id"] in self.d.held:
                continue
            # One final steer check before committing STARTED.
            if ledger.steer_pending(self.d.store, task["id"], batch["seen_ordinal"]):
                with self.d.store.tx() as tx:
                    ledger.skip_rest(tx, repo.task_dict(repo.task(self.d.store, task["id"])), batch["id"],
                                     "the person sent a new message first")
                self.d.publish(tx.events)
                return True
            break
        await self._executor.execute(task, need(agent.get_action(self.d.store, action["id"])), cap, params, flight)
        return True

    def _park_waiting(self, task_id: str, why: str) -> bool:
        with self.d.store.tx() as tx:
            row = repo.get_task(tx, task_id)
            if row is None or TaskState(row["state"]) != TaskState.RUNNING:
                return False
            repo.set_task_state(tx, task_id, TaskState.WAITING_RESOURCE, error=why)
        self.d.publish(tx.events)
        return True

    async def _poll_until_ready(self, task_id: str, cap: Capability, params, ctx: ActionContext) -> bool:
        """Poll until Resume or capability availability clears WAITING_RESOURCE; False if stopped."""
        while True:
            await asyncio.sleep(BUSY_POLL_S)
            row = repo.get_task(self.d.store, task_id)
            if row is None:
                return False
            state = TaskState(row["state"])
            if state == TaskState.RUNNING:
                if task_id in self.d.held:
                    if not self._park_waiting(task_id, PAUSED_BY_PERSON):
                        return False
                    continue
                return True  # the person pressed Resume
            if state != TaskState.WAITING_RESOURCE:
                return False
            if not await self._busy(task_id, cap, params, ctx):
                return True

    def _finish_waiting_resume(self, task_id: str) -> str:
        """Commit WAITING_RESOURCE -> RUNNING if still unpaused; returns 'run', 'wait', or 'stop'."""
        with self.d.store.tx() as tx:
            current = repo.get_task(tx, task_id)
            if current is None:
                return "stop"
            cur_state = TaskState(current["state"])
            if task_id in self.d.held:
                if cur_state == TaskState.RUNNING:
                    repo.set_task_state(tx, task_id, TaskState.WAITING_RESOURCE, error=PAUSED_BY_PERSON)
                outcome = "wait" if cur_state in (TaskState.RUNNING, TaskState.WAITING_RESOURCE) else "stop"
            elif cur_state == TaskState.RUNNING:
                return "run"
            elif cur_state != TaskState.WAITING_RESOURCE:
                return "stop"
            else:
                repo.set_task_state(tx, task_id, TaskState.RUNNING)
                outcome = "run"
        self.d.publish(tx.events)
        return outcome

    async def _until_free(self, task, cap: Capability, params, slot: Slot | None = None) -> bool:
        """While the person paused the task, or the capability says the world is busy (the person took
        over the pointer), the task waits in WAITING_RESOURCE and yields its execution slot so
        unrelated conversations aren't starved; Resume goes on at once. False: it was stopped meanwhile."""
        store, task_id = self.d.store, task["id"]
        ctx = ActionContext(self.d.env, "", task["conversation_id"], task_id)
        why = await self._busy(task_id, cap, params, ctx)
        if not why:
            return True
        if not self._park_waiting(task_id, why):
            return False
        while True:
            if slot is not None:
                slot.release()
            if not await self._poll_until_ready(task_id, cap, params, ctx):
                return False
            if slot is not None:
                await slot.acquire()
            row = repo.get_task(store, task_id)
            if row is None:
                return False
            state = TaskState(row["state"])
            if task_id in self.d.held:
                if state == TaskState.RUNNING and not self._park_waiting(task_id, PAUSED_BY_PERSON):
                    return False
                if state not in (TaskState.RUNNING, TaskState.WAITING_RESOURCE):
                    return False
                continue
            if state == TaskState.RUNNING:
                return True
            if state != TaskState.WAITING_RESOURCE:
                return False
            if await self._busy(task_id, cap, params, ctx):
                continue
            outcome = self._finish_waiting_resume(task_id)
            if outcome == "run":
                return True
            if outcome == "stop":
                return False

    async def _busy(self, task_id: str, cap: Capability, params, ctx: ActionContext) -> str:
        if task_id in self.d.held:
            return PAUSED_BY_PERSON
        why = await cap.busy(params, ctx)
        return PAUSED_BY_PERSON if task_id in self.d.held else why

    async def _meta(self, task, action, cap: Capability, params, flight: InFlight) -> bool:
        store, taskd = self.d.store, repo.task_dict(task)
        if cap.name == "plan.update":
            with store.tx() as tx:
                finish.save_plan(tx, taskd, action, params)
            self.d.publish(tx.events)
            return True
        if cap.name == "ask_user":
            with store.tx() as tx:
                finish.ask(tx, taskd, action, params)
            self.d.publish(tx.events)
            return False
        if cap.name == "memory.save":
            self._remember(task, action, params)
            return True
        with store.tx() as tx:  # task.finish
            repo.set_task_state(tx, task["id"], TaskState.VERIFYING)
            agent.update_action(tx, action["id"], Execution.STARTED, epoch=store.epoch)
        self.d.publish(tx.events)
        flight.action_id = action["id"]
        task = repo.task(store, task["id"])
        checked = await finish.run_checks(json.loads(task["plan"]), self.d.env)
        failed = [c for c in checked if c.result is not None and c.result.status == "failed"]
        seen = agent.batch_seen_ordinal(store, action["batch_id"])
        with store.tx() as tx:
            current = repo.get_task(tx, task["id"])
            if current is None:
                flight.action_id = None
                return False
            cur_state = TaskState(current["state"])
            if cur_state in TERMINAL:
                flight.action_id = None
                return False
            if cur_state == TaskState.CANCEL_REQUESTED:
                ledger.finish_action(tx, repo.task_dict(current), action, Execution.CANCELLED,
                                     "Stopped by the person before it finished.", is_error=True,
                                     disposition=Disposition.NONE)
                ledger.cancel_now(tx, task["id"])
            elif ledger.steer_pending(tx, task["id"], seen):  # they wrote while Mei checked: read it first
                ledger.finish_action(tx, taskd, action, Execution.SUCCEEDED, finish.STEERED, is_error=False,
                                     result={"ok": True, "summary": "Paused finishing to read your message"})
                repo.set_task_state(tx, task["id"], TaskState.RUNNING)
            elif failed and current["finish_attempts"] == 0 and not params.blocked:
                ledger.finish_action(tx, taskd, action, Execution.SUCCEEDED, finish.failures_text(failed), is_error=False,
                                     result={"ok": True, "summary": "Checked the result: something isn't right yet"})
                repo.increment_task_counter(tx, task["id"], "finish_attempts")
                repo.set_task_state(tx, task["id"], TaskState.RUNNING)
            else:
                finish.finished(tx, repo.task_dict(current), action, params, checked)
        self.d.publish(tx.events)
        flight.action_id = None
        return TaskState(repo.task(store, task["id"])["state"]) not in TERMINAL

    def _remember(self, task, action, params) -> None:
        """memory.save: where the words came from decides what it becomes (`mei/agent/context/remember.py`)."""
        store, taskd = self.d.store, repo.task_dict(task)
        _revision, config = repo.get_config(store)
        verdict = remember.judge(params.text, self._own_words(task), tainted=bool(task["tainted"]),
                                 auto_save=config.memory.auto_save)
        with store.tx() as tx:
            agent.update_action(tx, action["id"], Execution.STARTED, epoch=store.epoch)
            if not config.memory.enabled or verdict.status == "refused":
                why = "memory is off in Mei's Settings" if not config.memory.enabled else verdict.reason
                ledger.finish_action(tx, taskd, action, Execution.FAILED, f"Not saved: {why}.", is_error=True, error=why)
            else:
                same = mem.find_same(tx, params.text)
                if same is not None:
                    saved = mem.memory_view(same)
                else:
                    saved = mem.add_memory(tx, params.text.strip(), provenance=verdict.provenance,
                                           status=verdict.status, task_id=task["id"],
                                           conversation_id=task["conversation_id"])
                note = ("Already remembered." if same else "Saved." if saved["status"] == "active"
                        else f"Kept for the person to review: {verdict.reason}.")
                ledger.finish_action(tx, taskd, action, Execution.SUCCEEDED, note, is_error=False,
                                     result={"ok": True, "summary": f"Remembered: {saved['text']}",
                                             "memory_id": saved["id"], "memory_status": saved["status"],
                                             "data_class": "memory", "memory_ids": [saved["id"]]})
        self.d.publish(tx.events)

def hidden_tools(config) -> frozenset[str]:
    """Tools a setting turns off: memory's while memory is off, computer use's until it's allowed."""
    return (frozenset() if config.memory.enabled else MEMORY_TOOLS) | \
        (frozenset() if config.computer.enabled else COMPUTER_TOOLS)


def _judged_fields(proposal: decide.Proposal) -> dict:
    return {"effects": msgspec.to_builtins(proposal.effects),
            "resources": [msgspec.to_builtins(sub) for sub in proposal.subjects], "description": proposal.description}
