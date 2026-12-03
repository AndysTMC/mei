"""Rule 4: screen-visibility guard, preset autopilot (user-anchored / hands-off), and fallback ask."""

from pathlib import Path

from mei.guardrails.base import Decision, PolicyContext, PolicyRule, Scope, Subject, ask_decision
from mei.guardrails.path_rules import inside


class AutopilotRule(PolicyRule):
    """Terminal rule evaluating screen consent, preset-driven autopilot, or truthful approval prompt."""

    name = "autopilot"

    def evaluate(self, ctx: PolicyContext) -> Decision:
        facts, preset = ctx.facts, ctx.preset
        e = facts.effects
        scopes: tuple[Scope, ...] = ("once", "task", "always") if e.mutates == "local" and e.undo == "recorded" \
            else ("once", "task")
        if ctx.has_screen and not facts.screen_ok:
            return ask_decision("sees_screen", preset, scopes=scopes)
        if e.mutates == "local":
            # Once the task has read a document (tainted), only items named directly by the user go ahead.
            if preset.allow_user_anchored and all(
                s.provenance == "user" and (s.named or not facts.tainted)
                for s in facts.subjects
            ):
                return Decision("allow", "user_anchored")
            if not facts.tainted and preset.allow_model_in_home and all(
                _found_in_home(s, ctx.home) for s in facts.subjects
            ):
                return Decision("allow", "hands_off")
        theirs = all(s.provenance == "user" for s in facts.subjects)
        reason = "after_reading" if facts.tainted and theirs else "asks_first" if theirs else "needs_approval"
        return ask_decision(reason, preset, scopes=scopes)


def _found_in_home(s: Subject, home: Path) -> bool:
    if s.provenance == "user":
        return True
    return s.provenance == "model" and (s.kind != "path" or inside(Path(s.value), home))
