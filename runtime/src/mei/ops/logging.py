"""Structured JSON-lines logging with centralized secret redaction and `contextvars` correlation.

Provides `DefaultLogRedactor` (implementing `mei.domain.ports.LogRedactor`), recent log ring buffer
for the popup's Logs view (`RECENT`), and `bind_log_context` for per-task correlation IDs.
"""

import collections
import contextlib
import contextvars
import json
import logging
import re
import sys
from collections.abc import Iterable, Iterator, Sequence

from mei.domain.constants import StreamLimits
from mei.domain.ports import LogRedactor

_LOG_TASK_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("mei_task_id", default=None)
_LOG_CONVERSATION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("mei_conversation_id", default=None)
_LOG_TURN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("mei_turn_id", default=None)

_CONTEXT_VARS: dict[str, contextvars.ContextVar[str | None]] = {
    "task_id": _LOG_TASK_ID,
    "conversation_id": _LOG_CONVERSATION_ID,
    "turn_id": _LOG_TURN_ID,
}


@contextlib.contextmanager
def bind_log_context(
    *,
    conversation_id: str | None = None,
    task_id: str | None = None,
    turn_id: str | None = None,
) -> Iterator[None]:
    """Bind correlation IDs to the current asyncio task/context for structured JSON logs."""
    tokens: list[tuple[contextvars.ContextVar[str | None], contextvars.Token[str | None]]] = []
    for var, value in ((_LOG_CONVERSATION_ID, conversation_id), (_LOG_TASK_ID, task_id), (_LOG_TURN_ID, turn_id)):
        if value is not None:
            tokens.append((var, var.set(value)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


_SECRET_PATTERNS = [
    (re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s\"']+"), r"\1[redacted]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[redacted]"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{8})[A-Za-z0-9_-]+"), r"\1[redacted]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), "[redacted]"),
    (re.compile(r"(?i)([?&](?:api_?key|key|token|access_token)=)[^&\s]+"), r"\1[redacted]"),
]


class DefaultLogRedactor(LogRedactor):
    """Regex + exact-value redactor scrubbing known secrets and credential patterns."""

    def redact(self, text: str) -> str:
        for pattern, replacement in _SECRET_PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    def scrub(self, text: str, secrets: Sequence[str]) -> str:
        for secret in secrets:
            if len(secret) >= StreamLimits.MIN_API_KEY_LENGTH:
                text = text.replace(secret, "[redacted]")
        return self.redact(text)


DEFAULT_REDACTOR = DefaultLogRedactor()


def redact(text: str) -> str:
    """Mask recognized credential patterns in `text`."""
    return DEFAULT_REDACTOR.redact(text)


def scrub(text: str, secrets: Iterable[str]) -> str:
    """Remove exact known secret values (8+ chars), then apply pattern redaction."""
    return DEFAULT_REDACTOR.scrub(text, tuple(secrets))


def scrub_secret(text: str, secret: str) -> str:
    """Scrub a single credential (including legacy short secrets on word boundaries) plus secret patterns (SEC-04)."""
    token = secret.strip()
    cleaned = DEFAULT_REDACTOR.scrub(text, (token,))
    if 0 < len(token) < StreamLimits.MIN_API_KEY_LENGTH:
        cleaned = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", "[redacted]", cleaned)
    return cleaned


def _summary(record: logging.LogRecord) -> str:
    """The message, plus the exception's type and text on the same line when there is one."""
    message = record.getMessage()
    if record.exc_info and record.exc_info[1] is not None:
        error = record.exc_info[1]
        message = f"{message}: {type(error).__name__}: {error}"
    return redact(message)


def _correlation_fields(record: logging.LogRecord) -> dict[str, str]:
    """Allowlisted task/conversation/turn/client correlation IDs for JSON logs and Settings ring (OBS-01)."""
    fields: dict[str, str] = {}
    for key in ("task_id", "conversation_id", "turn_id", "client"):
        if hasattr(record, key):
            val = getattr(record, key)
            if val is not None:
                fields[key] = str(val)
        elif (var := _CONTEXT_VARS.get(key)) is not None and (bound := var.get()) is not None:
            fields[key] = bound
    return fields


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict = {"t": round(record.created, 3), "level": record.levelname.lower(), "logger": record.name,
                       "msg": redact(record.getMessage()), **_correlation_fields(record)}
        if record.exc_info:
            entry["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(entry, ensure_ascii=False)


class RecentLogs(logging.Handler):
    """The last N log entries, already redacted, with allowlisted correlation IDs for Settings logs (OBS-01)."""

    def __init__(self, size: int = 1000) -> None:
        super().__init__()
        self._entries: collections.deque[dict] = collections.deque(maxlen=size)
        self._next = 1

    def emit(self, record: logging.LogRecord) -> None:
        self._entries.append({
            "id": self._next,
            "t": round(record.created, 3),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": _summary(record),
            **_correlation_fields(record),
        })
        self._next += 1

    @property
    def last_id(self) -> int:
        self.acquire()
        try:
            return self._next - 1
        finally:
            self.release()

    def after(self, last_id: int) -> list[dict]:
        self.acquire()
        try:
            return [e for e in self._entries if e["id"] > last_id]
        finally:
            self.release()

    def clear(self) -> None:
        self.acquire()
        try:
            self._entries.clear()
        finally:
            self.release()


RECENT = RecentLogs()


def setup_logging(level: str = "info") -> None:
    """Configure stderr JSON-line logging and attach the redacted `RECENT` ring buffer."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger("mei")
    root.handlers.clear()
    root.addHandler(handler)
    root.addHandler(RECENT)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False
