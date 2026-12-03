"""Spoken reply phrasing, markdown-to-speech sentence splitting, and spoken commands (§11.2, §11.3, §11.6).

Turns streaming markdown replies into speakable sentences (omitting code blocks and tables with one
"The details are on screen."), matches spoken control phrases ("stop", "yes, do it", "no"), and
tracks which task's reply and spoken approval readback Mei is currently speaking.
"""

import itertools
import re
from collections.abc import Callable

from mei.protocol import Envelope

# ── Spoken commands & approval phrasing ──────────────────────────────────────

STOP = re.compile(r"^\s*(stop|cancel|cancel (that|it)|never ?mind|forget it|stop (that|it)|that's enough)[.!]?\s*$", re.I)
# Spoken approval (§11.6): only this explicit phrase, after Mei has read the action back.
CONFIRM = re.compile(r"^\s*(yes|yeah|yep)[,.]?\s+(do it|go ahead)[.!]?\s*$", re.I)
DECLINE = re.compile(r"^\s*(no|nope|don'?t|do not)([,.]?\s+(do it|don'?t|thanks|thank you))?[.!]?\s*$", re.I)
_HOME_PATH = re.compile(r"~/(?:([^/\s]+)/)*([^/\s]+)")


def spoken_ok(effects: dict) -> bool:
    """May a voice approve an action with these effects? (§11.6: a voice in the room isn't verified.)"""
    return (effects.get("mutates") == "local" and effects.get("undo") == "recorded"
            and effects.get("visibility", "private") == "private" and effects.get("disclosure", "none") != "off_machine"
            and not effects.get("loses_data", False))


def speakable_title(title: str) -> str:
    """A card title as it is said: "Move ~/Music/old.txt to the trash" → "move old.txt in Music to the trash"."""
    def say_path(m: re.Match) -> str:
        return f"{m.group(2)} in {m.group(1)}" if m.group(1) else f"{m.group(2)} in your home folder"
    text = _HOME_PATH.sub(say_path, title)
    return text[:1].lower() + text[1:]


# ── Markdown to speakable sentences ──────────────────────────────────────────

ON_SCREEN = "The details are on screen."
_ABBREVIATIONS = {"e.g", "i.e", "etc", "vs", "mr", "mrs", "ms", "dr", "prof", "st", "approx", "no", "fig"}
_BOUNDARY = re.compile(r"[.!?…]+[\"')\]]*\s+")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S*[^\s.,;:!?)\]\"']")  # not the sentence's own full stop
_LIST = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_HEADING = re.compile(r"^\s*#{1,6}\s+")
_MARKS = re.compile(r"(\*\*|__|\*|_|~~|`)")


def plain(line: str) -> str:
    """One line of markdown as words to say."""
    heading = bool(_HEADING.match(line))
    item = bool(_LIST.match(line))
    text = _HEADING.sub("", _LIST.sub("", line))
    text = _URL.sub("a link", _LINK.sub(r"\1", text))
    text = _MARKS.sub("", text).strip()
    if (heading or item) and text and text[-1] not in ".!?:;,":
        text += "."  # so items and headings are said as separate phrases
    return text


class Sentences:
    def __init__(self) -> None:
        self._line = ""  # the line still arriving
        self._said = 0  # characters of it already given out as sentences
        self._code = False
        self._left_out = False

    def feed(self, text: str) -> list[str]:
        """More of the reply; returns the sentences now complete."""
        out: list[str] = []
        self._line += text
        while "\n" in self._line:
            line, self._line = self._line.split("\n", 1)
            out += self._finish_line(line)
            self._said = 0
        if not self._code and not self._unspoken(self._line) and not _incomplete_syntax(self._line):
            spoken = plain(self._line)
            cut = _last_boundary(spoken)
            if cut > self._said:
                out += _split(spoken[self._said:cut])
                self._said = cut
        return out

    def flush(self) -> list[str]:
        """The reply is complete: whatever is left, and the note about what was left out."""
        out = self._finish_line(self._line)
        self._line, self._said = "", 0
        if self._left_out:
            out.append(ON_SCREEN)
            self._left_out = False
        return out

    def _finish_line(self, line: str) -> list[str]:
        if line.strip().startswith("```"):
            self._code = not self._code
            self._left_out = True
            return []
        if self._code or self._unspoken(line):
            return []
        return _split(plain(line)[self._said:])

    def _unspoken(self, line: str) -> bool:
        if line.lstrip().startswith("|"):  # a table row
            self._left_out = True
            return True
        return False


def _incomplete_syntax(line: str) -> bool:
    """Wait for the line to finish before speaking past a code-fence opener or an unclosed markdown link."""
    stripped = line.lstrip()
    if stripped.startswith("`"):
        return True
    open_br = line.rfind("[")
    if open_br != -1:
        tail = line[open_br:]
        if "]" not in tail:
            return True
        after_br = tail.split("]", 1)[1]
        if after_br.startswith("(") and ")" not in after_br:
            return True
    return False


def _ends(text: str) -> list[int]:
    """Where each complete sentence in `text` ends, skipping abbreviations ("e.g.", "vs.")."""
    ends = []
    for m in _BOUNDARY.finditer(text):
        before = text[:m.start()].split()
        if before and before[-1].lower().rstrip(".") in _ABBREVIATIONS:
            continue
        ends.append(m.end())
    return ends


def _last_boundary(text: str) -> int:
    return (_ends(text) or [0])[-1]


def _split(text: str) -> list[str]:
    cuts = [0, *_ends(text), len(text)]
    pieces = (text[a:b].strip() for a, b in itertools.pairwise(cuts))
    return [p for p in pieces if p and any(c.isalnum() for c in p)]


# ── Streaming reply follower ─────────────────────────────────────────────────


class Replies:
    def __init__(self, engine, say: Callable[[list[str]], None], end: Callable[[], None]) -> None:
        """`say(sentences)` queues them to be spoken; `end()` marks the reply (so far) complete."""
        self._engine = engine
        self._say = say
        self._end = end
        self.task: str | None = None  # the request being answered out loud
        # Spoken approval confirmation binds to (approval_id, conversation_id, task_id) and is only
        # armed once the readback finishes speaking (`arm_asking`).
        self._pending_asking: tuple[str, str | None, str | None] | None = None
        self._armed_asking: tuple[str, str | None, str | None] | None = None
        self._message: str | None = None  # its assistant message streaming now
        self._fed = 0  # characters of that message given to `_sentences`
        self._sentences = Sentences()

    @property
    def asking(self) -> str | None:
        """The approval Mei finished reading out and now waits on a spoken answer for."""
        return self._armed_asking[0] if self._armed_asking is not None else None

    def asking_for(self, conversation_id: str | None) -> str | None:
        """The armed spoken approval if it belongs to `conversation_id`, else None."""
        if self._armed_asking is None:
            return None
        approval_id, conv_id, _task_id = self._armed_asking
        if conv_id is not None and conv_id != conversation_id:
            return None
        return approval_id

    def arm_asking(self) -> bool:
        """Called when playback of the readback finishes cleanly; enables spoken confirmation."""
        if self._pending_asking is None:
            return False
        self._armed_asking, self._pending_asking = self._pending_asking, None
        return True

    def clear_asking(self) -> None:
        self._pending_asking = None
        self._armed_asking = None

    def follow(self, task_id: str | None) -> None:
        """Speak this task's reply (None: speak nothing more)."""
        self.task = task_id
        self.clear_asking()
        self._message, self._fed, self._sentences = None, 0, Sentences()

    def publish(self, event: Envelope) -> None:
        if self.task is None or event.task_id != self.task:
            return
        p = event.payload
        if event.type == "message.completed" and p["message"]["role"] == "assistant":
            content = p["message"]["content"]
            if p["message"]["id"] != self._message:  # streamed without deltas reaching us
                self._message, self._fed = p["message"]["id"], 0
            self._say(self._sentences.feed(content[self._fed:] + "\n"))
            self._fed = len(content)
        elif event.type == "approval.requested":
            self._ask_aloud(p["approval"], event.conversation_id, event.task_id)
        elif event.type == "approval.resolved":
            resolved_id = p.get("approval_id")
            if self._pending_asking is not None and self._pending_asking[0] == resolved_id:
                self._pending_asking = None
            if self._armed_asking is not None and self._armed_asking[0] == resolved_id:
                self._armed_asking = None
        elif event.type == "input.requested":
            self.clear_asking()
            self._say([*self._sentences.flush(), p["request"]["spec"]["question"]])
            self._end()
        elif event.type == "task.finished":  # however it ended, its reply (above) said how
            self.clear_asking()
            self._say(self._sentences.flush())
            self.task = None
            self._end()

    def delta(self, event: Envelope) -> None:
        """A piece of the reply streaming (ephemeral): say each sentence as it completes."""
        if self.task is None or event.task_id != self.task or event.type != "message.delta":
            return
        p = event.payload
        if p.get("message_id") != self._message:
            self._message, self._fed = p.get("message_id"), 0
        text = p.get("text") or ""
        self._fed += len(text)
        self._say(self._sentences.feed(text))

    def _ask_aloud(self, approval: dict, conversation_id: str | None, task_id: str | None) -> None:
        """Read the action back and listen for "yes, do it", if a voice may approve it (§11.6):
        local, undo recorded, private, nothing sent off this computer, no data lost. Otherwise the
        card on screen is the only way."""
        from mei.memory.store import agent

        effects = agent.action_effects(self._engine.store, approval["action_id"]) or {}
        disc = (approval.get("card") or {}).get("disclosure") or {}
        self.clear_asking()
        if spoken_ok(effects) and not bool(disc.get("discloses")):
            self._pending_asking = (approval["id"], conversation_id, task_id)
            ask = [f"I'd like to {speakable_title(approval['card']['title'])}.", "Say yes, do it, or no."]
        else:
            ask = ["I need your OK for that. It's on screen."]
        self._say(self._sentences.flush() + ask)
        self._end()  # this much is said; the task waits
