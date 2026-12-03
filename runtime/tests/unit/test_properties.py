"""Properties that must hold for every input, checked on generated ones (hypothesis).

The policy engine's floors (§13.2, decision 0031) are claims about all actions, not about the examples in
test_policy.py: nothing — no preset, no grant, no combination of effects — may switch one off. The
provider helpers read whatever an HTTP error body holds, so they must take any JSON without raising.
"""

import json
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from mei.tools.base import Effects, Env
from mei.guardrails.engine import PRESETS, Facts, Grant, Subject, evaluate, rules_for
from mei.guardrails.path_rules import PathRules
from mei.models.transport import http as http_stream
from mei.channels.voice.text import replies as speakable

HOME = Path("/home/u")
USER_DIRS = {"DOWNLOAD": HOME / "Downloads", "DOCUMENTS": HOME / "Documents", "PICTURES": HOME / "Pictures"}
ENV = Env(home=HOME, data_dir=HOME / ".local/share/mei", user_dirs=USER_DIRS)
RULES = PathRules(HOME, USER_DIRS, [ENV.data_dir])

PATHS = ["~/Documents/notes.txt", "~/Downloads/invoice.pdf", "~/Pictures/a.png", "~/project/main.py",
         "~/.ssh/id_ed25519", "~/.gnupg/key", "~/.local/share/mei/mei.db", "~/.bashrc",
         "~/.config/autostart/x.desktop", "~/.local/bin/tool", "/etc/hosts", "/tmp/scratch.txt"]

effects = st.builds(Effects, mutates=st.sampled_from(["no", "local", "external", "unknown"]),
                    undo=st.sampled_from(["n/a", "recorded", "none"]),
                    visibility=st.sampled_from(["private", "others"]),
                    disclosure=st.sampled_from(["none", "local", "off_machine"]), loses_data=st.booleans())
path_subjects = st.builds(
    Subject, kind=st.just("path"), value=st.sampled_from(PATHS).map(lambda p: str(ENV.path(p))),
    access=st.sampled_from(["read", "write"]), role=st.sampled_from(["", "folder", "cwd"]),
    provenance=st.sampled_from(["user", "untrusted", "model"]), named=st.booleans())
other_subjects = st.builds(
    Subject, kind=st.sampled_from(["app", "setting", "memory", "screen"]),
    value=st.sampled_from(["org.gnome.Nautilus", "a b", "m1", "screen"]),
    access=st.sampled_from(["read", "write"]), provenance=st.sampled_from(["user", "untrusted", "model"]))
subjects = st.lists(path_subjects | other_subjects, min_size=1, max_size=4).map(tuple)
facts = st.builds(Facts, capability=st.just("fs.move"), meta=st.just(False), effects=effects, subjects=subjects,
                  tainted=st.booleans(), always_ask=st.booleans(), screen_ok=st.booleans())
presets = st.sampled_from(list(PRESETS.values()))


@st.composite
def judged(draw):
    """An action, a preset, and grants: some made from this very action (so they cover it), some not."""
    f = draw(facts)
    made = st.builds(Grant, id=st.sampled_from(["g1", "g2", "g3"]),
                     capability=st.sampled_from(["fs.move", "fs.write"]),
                     rules=st.just(rules_for(f.subjects)) | st.just(()),
                     task_id=st.none() | st.just("t1"), discloses=st.booleans())
    return f, draw(presets), draw(st.lists(made, max_size=3, unique_by=lambda g: g.id))


def paths_of(f: Facts, access: str | None = None) -> list[Path]:
    return [Path(s.value) for s in f.subjects if s.kind == "path" and access in (None, s.access)]


@settings(max_examples=400)
@given(judged())
def test_no_preset_or_grant_switches_a_floor_off(case):
    f, preset, grants = case
    d = evaluate(f, preset, grants, RULES, HOME)
    by_id = {g.id: g for g in grants}
    read_only = (f.effects.mutates == "no" and f.effects.disclosure == "none"
                 and not f.effects.loses_data and f.effects.visibility != "others")
    has_screen = any(s.kind == "screen" for s in f.subjects)

    if any(RULES.denied(p) for p in paths_of(f)):
        assert d.decision == "deny"
        return
    if any(RULES.sensitive(p) for p in paths_of(f)) or f.always_ask:
        assert d.decision == "ask" and d.scopes == ("once",)
        return
    if read_only:
        if has_screen and not f.screen_ok and d.decision == "allow":
            assert d.grant_id is not None
        return
    if any(RULES.protected(p) or RULES.runs_code(p) for p in paths_of(f, "write")):
        assert d.decision == "ask" and d.scopes == ("once",)
        return
    if d.decision != "allow":
        assert d.decision == "ask"  # past the hard denials, the worst case is a question
        return
    # Allowed. Then every restriction that applies was met, not just one of them.
    if has_screen and not f.screen_ok:
        assert d.grant_id is not None
    untrusted = any(s.provenance == "untrusted" or (f.tainted and s.provenance == "model") for s in f.subjects)
    if f.effects.disclosure == "off_machine":
        assert not untrusted
        assert d.grant_id is not None and by_id[d.grant_id].discloses
    if f.effects.mutates == "unknown" or f.effects.loses_data or f.effects.visibility == "others":
        assert d.grant_id is not None and by_id[d.grant_id].task_id is not None
    if f.effects.mutates == "external":
        assert d.grant_id is not None  # nothing outside this computer changes on a preset alone


@given(judged())
def test_a_decision_is_well_formed(case):
    f, preset, grants = case
    d = evaluate(f, preset, grants, RULES, HOME)
    assert d.decision in ("allow", "ask", "deny") and d.reason
    if d.decision == "ask":
        assert d.scopes and d.default_scope in d.scopes
    else:
        assert d.scopes == ()
    if d.grant_id is not None:
        assert d.decision == "allow" and d.grant_id in {g.id for g in grants}


# ── Provider error bodies ───────────────────────────────────────────────────

anything = st.recursive(st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=20),
                        lambda inner: st.lists(inner, max_size=4) | st.dictionaries(
                            st.sampled_from(["error", "message", "code", "type", "status", "details", "reason", "x"]),
                            inner, max_size=5), max_leaves=12)


@given(anything)
def test_any_json_error_body_is_read_without_raising(value):
    body = json.dumps(value).encode()
    message = http_stream.error_message(body)
    assert isinstance(message, str) and len(message) <= 300
    assert isinstance(http_stream.error_code(body), str)
    assert isinstance(http_stream.key_rejected(401, body), bool)


@given(st.binary(max_size=200))
def test_a_body_that_is_not_json_is_read_without_raising(body):
    assert isinstance(http_stream.error_message(body), str)
    assert http_stream.error_code(body) == "" or isinstance(http_stream.error_code(body), str)
    assert isinstance(http_stream.key_rejected(401, body), bool)


@given(st.none() | st.text(max_size=12))
def test_retry_after_is_a_sane_delay_or_nothing(value):
    wait = http_stream.retry_after(value)
    assert wait is None or 0 <= wait < 86_400


# ── Speaking ────────────────────────────────────────────────────────────────


@given(st.text(alphabet=st.sampled_from("ab Mr. Dr.\n?!1,"), max_size=80))
def test_splitting_into_sentences_keeps_every_word_in_order(text):
    pieces = speakable._split(text)
    assert all(p == p.strip() and any(c.isalnum() for c in p) for p in pieces)
    kept = "".join("".join(p.split()) for p in pieces)
    whole = "".join(text.split())
    position = 0
    for char in kept:  # what is spoken is the text, in order, minus pieces with nothing to say
        position = whole.index(char, position) + 1
    assert sum(c.isalnum() for c in kept) == sum(c.isalnum() for c in whole)
