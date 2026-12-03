"""Rule 1: hard-deny blocklist, sensitive path floor, always-ask host floor, and safe read-only fast path."""

from mei.guardrails.base import Decision, PolicyContext, PolicyRule, ask_decision, covers, granted_decision


class BlocklistRule(PolicyRule):
    """Evaluates meta bypass, hard-deny paths, sensitive/host floors, and pure read-only actions."""

    name = "blocklist"

    def evaluate(self, ctx: PolicyContext) -> Decision | None:
        facts, preset, rules = ctx.facts, ctx.preset, ctx.rules
        e = facts.effects
        if facts.meta:
            return Decision("allow", "meta")
        if any(rules.denied(p) for p in ctx.paths):
            return Decision("deny", "hard_deny")
        if any(rules.sensitive(p) for p in ctx.paths):
            return ask_decision("sensitive", preset, floor=True)
        if facts.always_ask:
            return ask_decision("host_command", preset, floor=True)
        # Pure read-only (no mutation, tool egress, cloud content disclosure, data loss, or external visibility):
        # safe unless it sees the screen (ADR 0039), which needs the screen switch or a covering grant.
        if (e.mutates == "no" and e.disclosure == "none" and not facts.content_disclosure_provider
                and not e.loses_data and e.visibility != "others"):
            if not ctx.has_screen:
                return Decision("allow", "read_only")
            if facts.screen_ok:
                return Decision("allow", "screen_ok")
            return granted_decision(next((g for g in ctx.grants if covers(g, facts)), None)) \
                or ask_decision("sees_screen", preset, scopes=("once", "task", "always"))
        return None
