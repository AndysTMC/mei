"""Normalize OpenAI-compatible stream chunks into answer text and reasoning.

Providers disagree on where reasoning goes: `reasoning_content`/`reasoning`/`thinking` fields,
`reasoning_details`, typed content parts, or `<think>`-style tags inside the answer (split across
chunks). This keeps reasoning out of the answer in all of those shapes.
"""

import re

REASONING_TAG_NAMES = ("think", "thinking", "reasoning", "thought", "reasoning_scratchpad")
OPEN_TAGS = tuple(f"<{n}>" for n in REASONING_TAG_NAMES)
CLOSE_TAGS = tuple(f"</{n}>" for n in REASONING_TAG_NAMES)
ALL_TAGS = OPEN_TAGS + CLOSE_TAGS
MAX_TAG_LENGTH = max(len(t) for t in ALL_TAGS)
MAX_MIDLINE_HOLD = 4096  # bounded lookahead so mid-line <tag>...</tag> is chunk-invariant (PROV-101)
_TAG_ALTS = "|".join(REASONING_TAG_NAMES)
_ORPHAN_CLOSE = re.compile(rf"</(?:{_TAG_ALTS})>[ \t\r\n]*", re.IGNORECASE | re.ASCII)
_OPEN_RE = re.compile(rf"<({_TAG_ALTS})>", re.IGNORECASE | re.ASCII)
_CLOSE_BY_NAME = {n: re.compile(rf"</{n}>", re.IGNORECASE | re.ASCII) for n in REASONING_TAG_NAMES}


class StreamNormalizer:
    def __init__(self) -> None:
        self._embedded = _EmbeddedReasoningStream()
        self._thinking = ""

    def consume(self, chunk: object) -> tuple[str, str]:
        """Returns (answer_delta, thinking_delta) for one parsed chunk."""
        choice = _first_choice(chunk)
        if choice is None:
            return "", ""
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else None
        content, typed_thinking = _typed_content(delta.get("content") if delta else None)
        refusal = delta.get("refusal") if delta and isinstance(delta.get("refusal"), str) else ""
        text = choice.get("text")
        if content and refusal:
            visible = content if refusal in content else f"{content}{refusal}"
        else:
            visible = content or refusal or (text if isinstance(text, str) else "")
        embedded_text, embedded_thinking = self._embedded.feed(visible)
        raw = "\n\n".join(_unique([*_structured_reasoning(delta, True), *typed_thinking, embedded_thinking], True))
        thinking = separate_glued_reasoning_blocks(self._thinking, raw)
        self._thinking += thinking
        return embedded_text, thinking

    def flush(self) -> tuple[str, str]:
        text, thinking = self._embedded.flush()
        thinking = separate_glued_reasoning_blocks(self._thinking, thinking)
        self._thinking += thinking
        return text, thinking


def separate_glued_reasoning_blocks(previous: str, delta: str) -> str:
    """Some providers stream `**Title**body**Next**body` summaries with no break between blocks."""
    if not previous or not delta or not delta.startswith("**") or previous[-1].isspace():
        return delta
    if "**" not in delta[2:]:
        return delta
    return "\n\n" + delta


def _first_choice(root: object) -> dict | None:
    if not isinstance(root, dict) or not isinstance(root.get("choices"), list) or not root["choices"]:
        return None
    first = root["choices"][0]
    return first if isinstance(first, dict) else None


def _typed_content(value: object) -> tuple[str, list[str]]:
    if isinstance(value, str):
        return value, []
    if not isinstance(value, list):
        return "", []
    content = ""
    thinking: list[str] = []
    for part in value:
        if not isinstance(part, dict):
            continue
        kind = part.get("type", "").lower() if isinstance(part.get("type"), str) else ""
        if "thinking" in kind or "reasoning" in kind:
            text = _first_string(part, ("thinking", "reasoning", "summary", "text", "content"))
            if text:
                thinking.append(text)
            continue
        if kind == "refusal":
            content += _first_string(part, ("refusal", "text", "content"))
            continue
        content += _first_string(part, ("text", "content", "output_text"))
    return content, thinking


def _structured_reasoning(message: dict | None, preserve_whitespace: bool = False) -> list[str]:
    if not message:
        return []
    parts: list[str] = []
    for key in ("reasoning", "reasoning_content", "thinking"):
        value = message.get(key)
        if isinstance(value, str) and (value if preserve_whitespace else value.strip()):
            parts.append(value)
    details = message.get("reasoning_details")
    if isinstance(details, list):
        for detail in details:
            text = _first_string(detail, ("summary", "thinking", "content", "text")) if isinstance(detail, dict) else ""
            if text:
                parts.append(text)
    return _unique(parts, preserve_whitespace)


def _first_string(record: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _unique(parts: list[str], preserve_whitespace: bool = False) -> list[str]:
    out: list[str] = []
    for part in parts:
        if not part or (not preserve_whitespace and not part.strip()) or part in out:
            continue
        out.append(part)
    return out


def _strip_orphan_close_tags(text: str) -> str:
    return _ORPHAN_CLOSE.sub("", text) if "</" in text else text


def _max_partial_tag_suffix(buffer: str, tags: tuple[str, ...]) -> int:
    # Tag names are pure ASCII; checking isascii() avoids Unicode .lower() length expansion (e.g. İ -> i̇).
    for length in range(min(len(buffer), MAX_TAG_LENGTH - 1), 0, -1):
        suffix = buffer[-length:]
        if not suffix.isascii():
            continue
        lower = suffix.lower()
        if any(len(tag) > length and tag.startswith(lower) for tag in tags):
            return length
    return 0


class _EmbeddedReasoningStream:
    """Splits `<think>…</think>` (and friends) out of streamed answer text.

    An opening tag only counts at the start of a line, so prose that mentions `<think>` stays
    visible; a complete pair counts anywhere (buffered up to `MAX_MIDLINE_HOLD` chars so chunk
    splits inside a mid-line pair match single-chunk parsing). Partial tags at a chunk boundary
    are held back, and all matches use original string spans so length-changing Unicode `.lower()`
    never corrupts indices (PROV-101).
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._inside: str | None = None
        self._at_line_boundary = True

    def feed(self, text: str) -> tuple[str, str]:
        if not text:
            return "", ""
        buffer = self._buffer + text
        self._buffer = ""
        content = ""
        thinking = ""
        while buffer:
            if self._inside:
                close_re = _CLOSE_BY_NAME[self._inside]
                close_tag = f"</{self._inside}>"
                match = close_re.search(buffer)
                if match is None:
                    held = _max_partial_tag_suffix(buffer, (close_tag,))
                    thinking += buffer[:-held] if held else buffer
                    self._buffer = buffer[-held:] if held else ""
                    return content, thinking
                thinking += buffer[: match.start()]
                buffer = buffer[match.end():]
                self._inside = None
                continue
            pair = _closed_pair(buffer)
            opening = _boundary_open(buffer, self._at_line_boundary)
            if pair and (not opening or pair[0] <= opening[0]):
                preceding = _strip_orphan_close_tags(buffer[: pair[0]])
                content += preceding
                self._update_boundary(preceding)
                thinking += pair[2]
                buffer = buffer[pair[1]:]
                continue
            if opening:
                preceding = _strip_orphan_close_tags(buffer[: opening[0]])
                content += preceding
                self._update_boundary(preceding)
                self._inside = opening[2]
                buffer = buffer[opening[0] + opening[1]:]
                continue
            midline = _OPEN_RE.search(buffer)
            if midline is not None and len(buffer) - midline.start() <= MAX_MIDLINE_HOLD:
                preceding = _strip_orphan_close_tags(buffer[: midline.start()])
                content += preceding
                self._update_boundary(preceding)
                self._buffer = buffer[midline.start():]
                return content, thinking
            held = _max_partial_tag_suffix(buffer, ALL_TAGS)
            visible = _strip_orphan_close_tags(buffer[:-held] if held else buffer)
            content += visible
            self._update_boundary(visible)
            self._buffer = buffer[-held:] if held else ""
            return content, thinking
        return content, thinking

    def flush(self) -> tuple[str, str]:
        if self._inside:
            thinking = self._buffer
            tail = ""
        else:
            tail = _strip_orphan_close_tags(self._buffer)
            thinking = ""
        self._buffer = ""
        self._inside = None
        self._at_line_boundary = True
        return tail, thinking

    def _update_boundary(self, text: str) -> None:
        if not text:
            return
        last = text.rfind("\n")
        if last >= 0:
            self._at_line_boundary = not text[last + 1:].strip()
        elif text.strip():
            self._at_line_boundary = False


def _closed_pair(buffer: str) -> tuple[int, int, str] | None:
    for match in _OPEN_RE.finditer(buffer):
        name = match.group(1).lower()
        close = _CLOSE_BY_NAME[name].search(buffer, match.end())
        if close is not None:
            return (match.start(), close.end(), buffer[match.end(): close.start()])
    return None


def _boundary_open(buffer: str, at_line_boundary: bool) -> tuple[int, int, str] | None:
    for match in _OPEN_RE.finditer(buffer):
        start = match.start()
        preceding = buffer[:start]
        last = preceding.rfind("\n")
        boundary = (not preceding[last + 1:].strip()) if last >= 0 else (at_line_boundary and not preceding.strip())
        if boundary:
            return (start, match.end() - start, match.group(1).lower())
    return None
