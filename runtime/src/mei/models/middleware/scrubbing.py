"""Credential-scrubbing provider middleware (SEC-04, REL-05).

Wraps any `ModelProvider` so neither stream events nor provider errors can reflect the active API key,
using a prefix-aware exact scrubber with zero holdback on ordinary text.
"""

import json
import logging
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing

from mei.models.base import (
    Done,
    ModelEvent,
    ModelProvider,
    ModelRequest,
    Provider,
    ProviderError,
    ReplayData,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolCalled,
)
from mei.ops.logging import scrub_secret

log = logging.getLogger("mei.models.middleware")
_WORD_CHAR = re.compile(r"[A-Za-z0-9_]")


def _short_boundary_re(secret: str, *, require_following_nonword: bool) -> re.Pattern[str]:
    lookahead = r"(?=[^A-Za-z0-9_])" if require_following_nonword else r"(?![A-Za-z0-9_])"
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(secret)}{lookahead}")


def _prefix_hold_len(buf: str, secret: str, *, short: bool) -> int:
    """Smallest trailing suffix length of `buf` that could still grow into `secret` (REL-05)."""
    if not buf or not secret:
        return 0
    if short:
        if buf.endswith(secret):
            before = buf[len(buf) - len(secret) - 1] if len(buf) > len(secret) else ""
            if not before or not _WORD_CHAR.match(before):
                return len(secret)
        max_k = min(len(buf), len(secret) - 1)
        for k in range(max_k, 0, -1):
            if buf.endswith(secret[:k]):
                before = buf[len(buf) - k - 1] if len(buf) > k else ""
                if not before or not _WORD_CHAR.match(before):
                    return k
        return 0
    max_k = min(len(buf), len(secret) - 1)
    for k in range(max_k, 0, -1):
        if buf.endswith(secret[:k]):
            return k
    return 0


class _ExactScrubber:
    """Prefix-aware exact secret scrubber across arbitrary streamed text chunks (SEC-04, REL-05)."""

    def __init__(self, secret: str) -> None:
        self._secret = secret
        self._short = 0 < len(secret) < 8
        self._mid_re = _short_boundary_re(secret, require_following_nonword=True) if self._short else None
        self._end_re = _short_boundary_re(secret, require_following_nonword=False) if self._short else None
        self._buf = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        if not self._secret:
            return chunk
        self._buf += chunk
        if self._mid_re is not None:
            self._buf = self._mid_re.sub("[redacted]", self._buf)
        else:
            self._buf = self._buf.replace(self._secret, "[redacted]")
        hold = _prefix_hold_len(self._buf, self._secret, short=self._short)
        if hold == 0:
            out, self._buf = self._buf, ""
            return out
        cut = len(self._buf) - hold
        out, self._buf = self._buf[:cut], self._buf[cut:]
        return out

    def flush(self) -> str:
        if not self._buf:
            return ""
        if self._end_re is not None:
            out = self._end_re.sub("[redacted]", self._buf)
        elif self._secret:
            out = self._buf.replace(self._secret, "[redacted]")
        else:
            out = self._buf
        self._buf = ""
        return out

    def discard(self) -> None:
        """Drop any ambiguous trailing secret-prefix fragment on early cancel/interruption."""
        self._buf = ""


def _text_has_secret(text: str, secret: str) -> bool:
    if not secret:
        return False
    if len(secret) >= 8:
        return secret in text
    return _short_boundary_re(secret, require_following_nonword=False).search(text) is not None


def _contains_secret(value: object, secret: str) -> bool:
    if not secret:
        return False
    if isinstance(value, str):
        if _text_has_secret(value, secret):
            return True
        if "\\u" in value or "\\U" in value:
            try:
                parsed = json.loads(value)
            except ValueError:
                return False
            return parsed != value and _contains_secret(parsed, secret)
        return False
    if isinstance(value, dict):
        return any(_contains_secret(k, secret) or _contains_secret(v, secret) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_secret(item, secret) for item in value)
    return False


def _tool_call_has_secret(call: ToolCall, secret: str) -> bool:
    if not secret:
        return False
    if any(_text_has_secret(field, secret) for field in (call.id, call.name, call.arguments, call.signature)):
        return True
    try:
        parsed = json.loads(call.arguments)
    except ValueError:
        return False
    return _contains_secret(parsed, secret)


def _scrub_secret_text(text: str, secret: str) -> str:
    return scrub_secret(text, secret)


def _scrub_value(value: object, secret: str) -> object:
    if isinstance(value, str):
        return _scrub_secret_text(value, secret)
    if isinstance(value, dict):
        return {_scrub_value(k, secret) if isinstance(k, str) else k: _scrub_value(v, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_value(item, secret) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(item, secret) for item in value)
    return value


class KeyScrubbingProvider(ModelProvider):
    """Decorator wrapping a provider so neither stream output nor errors can leak the request key."""

    def __init__(self, inner: Provider, key: str) -> None:
        self.inner = inner
        self._key = key
        self._secret = key.strip()
        self.label = inner.label
        self.model = inner.model

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent]:
        text_scrubber = _ExactScrubber(self._secret)
        think_scrubber = _ExactScrubber(self._secret)

        def flush_events() -> list[ModelEvent]:
            pending: list[ModelEvent] = []
            if thinking := think_scrubber.flush():
                pending.append(ThinkingDelta(thinking))
            if text := text_scrubber.flush():
                pending.append(TextDelta(text))
            return pending

        try:
            async with aclosing(self.inner.stream(request)) as events:
                async for event in events:
                    if isinstance(event, TextDelta):
                        if out := text_scrubber.feed(event.text):
                            yield TextDelta(out)
                    elif isinstance(event, ThinkingDelta):
                        if out := think_scrubber.feed(event.text):
                            yield ThinkingDelta(out)
                    elif isinstance(event, ToolCalled):
                        if _tool_call_has_secret(event.call, self._secret):
                            log.warning("%s: refused a tool call that reflected the request credential", self.label)
                            raise ProviderError(
                                f"{self.label}: refused a tool call that reflected a credential",
                                retryable=False,
                            )
                        for pending in flush_events():
                            yield pending
                        yield event
                    elif isinstance(event, ReplayData):
                        if _contains_secret(event.replay.data, self._secret):
                            log.warning("%s: dropped replay data containing a reflected credential", self.label)
                            continue
                        yield event
                    elif isinstance(event, Done):
                        for pending in flush_events():
                            yield pending
                        yield event
                    else:
                        yield event
            for pending in flush_events():
                yield pending
        except ProviderError as e:
            text_scrubber.discard()
            think_scrubber.discard()
            e.message = _scrub_secret_text(e.message, self._secret)
            if e.details:
                scrubbed = _scrub_value(e.details, self._secret)
                if isinstance(scrubbed, dict):
                    e.details = scrubbed
            raise
        finally:
            text_scrubber.discard()
            think_scrubber.discard()
