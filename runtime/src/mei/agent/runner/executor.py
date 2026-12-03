"""Single-action execution, verification, handoff, artifact storage, and in-doubt settlement (§8.2, §10.3, §15).

Extracted from `TaskLoop` so capability invocation, error/disposition mapping, postcondition checks,
password-handoff scrubbing, and crash-recovery probing live in one focused collaborator.
"""

import asyncio
import base64
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import msgspec

from mei.agent.context.ending import InFlight
from mei.agent.runner import ledger
from mei.domain.states import Disposition, Execution, TaskState, Verification
from mei.memory.store import agent, repo
from mei.ops.runtime import need
from mei.tools.base import CONTENT_CLASSES, ActionContext, ActionResult, Capability, CapabilityError, CheckResult, Env
from mei.tools.builtin.computer import HANDOFF_DONE, HANDOFF_SKIP

log = logging.getLogger("mei.loop")
MAX_ACTION_S = 600.0


def judged_paths(action) -> dict[str, tuple[str, ...]]:
    """Each path role → the values policy recorded for it, in order: what the run may act on (`fs_at.py`)."""
    judged: dict[str, tuple[str, ...]] = {}
    for r in json.loads(action["resources"] or "[]"):
        if r.get("kind") == "path":
            judged[r["role"]] = (*judged.get(r["role"], ()), r["value"])
    return judged


def touches_sensitive(env: Env, action, sources: list[str]) -> bool:
    """True when an action was judged sensitive or read any path classified sensitive/denied."""
    try:
        if action["decision_reason"] == "sensitive":
            return True
    except (KeyError, IndexError):
        pass
    rules = env.rules
    for r in json.loads(action["resources"] or "[]"):
        if isinstance(r, dict) and r.get("kind") == "path":
            val = r.get("value")
            if isinstance(val, str) and val and (rules.sensitive(Path(val)) or rules.denied(Path(val))):
                return True
    return any(isinstance(s, str) and s and (rules.sensitive(Path(s)) or rules.denied(Path(s))) for s in sources)


class ActionExecutor:
    """Runs one authorized capability, verifies its postcondition, persists its ledger outcome, and probes in-doubt actions."""

    def __init__(self, deps) -> None:
        self.d = deps

    async def execute(self, task, action, cap: Capability, params, flight: InFlight) -> None:
        """Persist STARTED before effects, run `cap`, verify postcondition, and record the durable result."""
        store = self.d.store
        with store.tx() as tx:
            agent.update_action(tx, action["id"], Execution.STARTED, epoch=store.epoch)  # durable before any effect
        self.d.publish(tx.events)
        flight.action_id = action["id"]
        self.d.boundary("action_started")
        ctx = ActionContext(self.d.env, action["id"], task["conversation_id"], task["id"], judged_paths(action))
        timeout = min(cap.timeout_s, MAX_ACTION_S)
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(cap.run(params, ctx), timeout)
        except CapabilityError as e:
            pre_effect = e.error_class in ("invalid", "not_found", "exists", "permission", "unavailable", "changed")
            disposition = e.disposition if e.disposition is not None else (Disposition.NONE if pre_effect else Disposition.UNKNOWN)
            result = ActionResult(ok=False, observation=e.message, error_class=e.error_class, summary=e.message,
                                  disposition=disposition)
        except TimeoutError:
            result = ActionResult(ok=False, observation=f"It didn't finish within {int(timeout)} s.",
                                  error_class="timeout", summary="Timed out", disposition=Disposition.UNKNOWN)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s failed", cap.name, extra={"task_id": task["id"]})
            result = ActionResult(ok=False, observation="It failed inside Mei (see the Mei runtime log).",
                                  error_class="failed", summary="Failed", disposition=Disposition.UNKNOWN)
        self.d.boundary("action_ran")
        if result.ok and result.handoff:
            self._hand_off(task, action, result.handoff, redact_input=result.redact_input)
            flight.action_id = None
            return
        check: CheckResult | None = None
        if result.ok:
            try:
                check = await cap.verify(params, result, ctx)
            except Exception as e:  # noqa: BLE001  a check that breaks proves nothing either way
                log.warning("checking %s failed: %s", cap.name, e, extra={"task_id": task["id"]})
                check = CheckResult(status="unverifiable", detail="the check itself failed")
        self._record(task, action, result, check, int((time.monotonic() - started) * 1000))
        flight.action_id = None
        self.d.boundary("action_recorded")

    def scrub_proposed_call_args(self, tool_name: str, arguments: str) -> str:
        """Redact proposed text before persisting if `desktop_act` targets a known password field (SEC-07)."""
        if tool_name != "desktop_act" or self.d.env.desktop is None:
            return arguments
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return arguments
        if not isinstance(parsed, dict) or parsed.get("action") not in ("set_text", "type"):
            return arguments
        snap = parsed.get("snapshot")
        elem = parsed.get("element")
        if not isinstance(snap, str) or not isinstance(elem, str) or not elem:
            return arguments
        seen = self.d.env.desktop.seen(snap)
        node = seen.nodes.get(elem) if seen is not None else None
        if node is not None and node.get("role") == "password text" and isinstance(parsed.get("text"), str) and parsed["text"]:
            parsed["text"] = "[redacted]"
            return json.dumps(parsed)
        return arguments

    def _hand_off(self, task, action, question: str, *, redact_input: bool = False) -> None:
        """A step only the person may do (§10.3: a password field): the action stays started, and the
        task waits for them to say Done (`engine.answer_input` finishes it)."""
        with self.d.store.tx() as tx:
            if redact_input:
                safe_desc = action["description"] or "Ask you to fill in a field"
                if "“" in safe_desc and safe_desc.startswith(("Type ", "Set ")):
                    safe_desc = "Ask you to fill in a field"
                agent.scrub_sensitive_action(tx, action["id"], description=safe_desc)
            agent.create_input_request(tx, repo.task_dict(task), "handoff",
                                       {"question": question, "choices": [HANDOFF_DONE, HANDOFF_SKIP], "fields": []},
                                       action_id=action["id"])
            repo.set_task_state(tx, task["id"], TaskState.WAITING_INPUT)
        self.d.publish(tx.events)

    def _record(self, task, action, result: ActionResult, check: CheckResult | None, elapsed_ms: int) -> None:
        mutating = (json.loads(action["effects"]) or {}).get("mutates", "no") != "no"
        observation = result.observation if result.ok else f"Error ({result.error_class or 'failed'}): {result.observation}"
        if check is not None and check.status == "failed":
            observation += f"\n(Mei checked afterwards: it didn't take effect. {check.detail})"
        stored = msgspec.to_builtins(result)
        stored.pop("observation")
        stored["images"] = self._keep_images(task, action, stored.pop("images"))
        if result.data_class in ("file_content", "clipboard") and touches_sensitive(self.d.env, action, result.sources):
            stored["sensitive"] = True
        if check is not None:
            stored["check"] = check.detail
        if not mutating:
            disposition = Disposition.NONE
        elif result.disposition is not None:
            disposition = Disposition(result.disposition)
        else:
            disposition = Disposition.CONFIRMED if result.ok else Disposition.UNKNOWN
        with self.d.store.tx() as tx:
            ledger.finish_action(tx, repo.task_dict(task), action, Execution.SUCCEEDED if result.ok else Execution.FAILED, observation,
                                 is_error=not result.ok, result=stored,
                                 verification=check.status if check else Verification.NOT_APPLICABLE,
                                 disposition=disposition,
                                 error=None if result.ok else result.observation[:500])
            # Content others wrote (a document, the clipboard, a screen) taints the task; a listing doesn't.
            taints = result.trust == "untrusted" and result.data_class in CONTENT_CLASSES
            repo.record_task_activity(tx, task["id"], elapsed_ms, taints)
        self.d.publish(tx.events)

    def _keep_images(self, task, action, images: list[str]) -> list[str]:
        """Pictures go to the conversation's artifacts (deleted with it), not into the ledger."""
        paths = []
        folder = self.d.env.artifacts(task["conversation_id"])
        for i, data in enumerate(images[:2]):
            try:
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                path = folder / f"{action['id']}-{i}.png"
                path.write_bytes(base64.b64decode(data, validate=True))
                paths.append(str(path))
            except (OSError, ValueError) as e:
                log.warning("couldn't keep a picture: %s", e, extra={"task_id": task["id"]})
        return paths

    async def settle_in_doubt(
        self,
        task,
        batch,
        action,
        flight: InFlight,
        *,
        on_meta: Callable[..., Awaitable[bool]],
        on_authorized: Callable[..., Awaitable[bool]],
        slot=None,
    ) -> bool:
        """An action that was running when Mei died (§15): re-run if safe, else probe, else ask the person."""
        cap = need(self.d.registry.get(action["capability"]))
        params = self.d.registry.decode(cap, action["params"])
        if cap.meta:
            with self.d.store.tx() as tx:
                agent.update_action(tx, action["id"], Execution.AUTHORIZED, disposition=Disposition.NONE)
            self.d.publish(tx.events)
            return await on_meta(task, need(agent.get_action(self.d.store, action["id"])), cap, params, flight)
        if cap.idempotent:
            # Repeatability does not grant authority. Use the ordinary approval, busy and policy
            # checks, including revocations and settings changed while the runtime was down.
            with self.d.store.tx() as tx:
                mutating = (json.loads(action["effects"] or "{}")).get("mutates", "no") != "no"
                agent.update_action(tx, action["id"], Execution.AUTHORIZED,
                                    disposition=Disposition.UNKNOWN if mutating else Disposition.NONE)
            self.d.publish(tx.events)
            return await on_authorized(task, batch, need(agent.get_action(self.d.store, action["id"])), flight, slot)
        try:
            disposition = await cap.probe(params, ActionContext(self.d.env, action["id"], task["conversation_id"], task["id"],
                                                                judged_paths(action)))
        except Exception as e:  # noqa: BLE001  a probe that breaks leaves the effect unknown
            log.warning("probing %s failed: %s", cap.name, e, extra={"task_id": task["id"]})
            disposition = Disposition.UNKNOWN
        taskd = repo.task_dict(task)
        with self.d.store.tx() as tx:
            if disposition == Disposition.CONFIRMED:
                ledger.finish_action(tx, taskd, action, Execution.SUCCEEDED, f"Done before Mei restarted: {action['description']}.",
                                     is_error=False, disposition=Disposition.CONFIRMED,
                                     result={"ok": True, "summary": action["description"]})
            elif disposition == Disposition.NONE:
                ledger.finish_action(tx, taskd, action, Execution.FAILED, "Not done: Mei restarted before it ran. You can try "
                                     "it again.", is_error=True, disposition=Disposition.NONE, error="interrupted")
            else:
                ledger.ask_in_doubt(tx, taskd, action)
        self.d.publish(tx.events)
        return disposition != Disposition.UNKNOWN
