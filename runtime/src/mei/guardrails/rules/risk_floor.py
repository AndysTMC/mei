"""Rule 2: non-overridable safety floors (missing subjects, protected folders, code-execution paths)."""

from pathlib import Path

from mei.guardrails.base import Decision, PolicyContext, PolicyRule, ask_decision


class RiskFloorRule(PolicyRule):
    """Enforces floor rows that no preset or standing grant can bypass."""

    name = "risk_floor"

    def evaluate(self, ctx: PolicyContext) -> Decision | None:
        facts, preset, rules = ctx.facts, ctx.preset, ctx.rules
        if not facts.subjects:
            return ask_decision("no_resources", preset, floor=True)
        writes = [Path(s.value) for s in facts.subjects if s.kind == "path" and s.access == "write"]
        if any(rules.protected(p) for p in writes):
            return ask_decision("protected_folder", preset, floor=True)
        if any(rules.runs_code(p) for p in writes):
            return ask_decision("runs_code", preset, floor=True)
        return None
