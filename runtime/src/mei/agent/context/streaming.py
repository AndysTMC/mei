"""One model call, streamed (§8.2, §12.4): coalesced deltas, draft checkpoints, transient retries.

Deltas are published every 33 ms at most; a draft is saved every 2 s or 2 KB so an interrupted
reply can still be shown. A transient refusal that comes before any output is retried with
jittered backoff: nothing was produced, so asking again can't duplicate anything.
"""

import asyncio
import logging
import random
import re
import time
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, field, replace

from mei.agent.base import EventPublisher
from mei.domain.constants import StreamLimits
from mei.protocol import Envelope
from mei.models.base import (CompatibilityFallback, Done, ModelRequest, Provider, ProviderError, Replay,
                                ReplayData, TextDelta, ThinkingDelta, ToolCall, ToolCalled, Usage, without_images)
from mei.memory.store import repo
from mei.memory.store.db import Store, iso_now, new_id

log = logging.getLogger("mei.engine")

DELTA_COALESCE_S = StreamLimits.DELTA_COALESCE_S
DRAFT_EVERY_S = StreamLimits.DRAFT_EVERY_S
DRAFT_EVERY_CHARS = StreamLimits.DRAFT_EVERY_CHARS
CALL_TIMEOUT_S = StreamLimits.CALL_TIMEOUT_S
MAX_ATTEMPTS = StreamLimits.MAX_ATTEMPTS
RETRY_BASE_S = StreamLimits.RETRY_BASE_S
MAX_RETRY_WAIT_S = StreamLimits.MAX_RETRY_WAIT_S


@dataclass
class Stream:
    """An assistant message being streamed. `text`/`thinking` hold what was already published."""

    conversation_id: str
    task_id: str
    turn_id: str
    message_id: str
    text: str = ""
    thinking: str = ""
    chunk: int = 0
    pending_text: str = ""
    pending_thinking: str = ""
    flush_handle: asyncio.TimerHandle | None = None
    draft_at: float = field(default_factory=time.monotonic)
    draft_len: int = 0

    def view(self) -> dict:
        return {"conversation_id": self.conversation_id, "task_id": self.task_id,
                "message_id": self.message_id, "text": self.text, "thinking": self.thinking,
                "chunk": self.chunk}


@dataclass
class Reply:
    text: str
    thinking: str
    calls: list[ToolCall]
    replay: Replay | None
    usage: Usage | None
    duration_ms: int
    tools_dropped: bool = False  # the model refused tools, so the call was repeated without them
    cut: str = ""  # the model stopped early: "length" (its limit) or "filtered" (its safety filter)
    calls_complete: bool = True  # False if length/filter cut discarded unconfirmed tool proposals (REL-04)


class Streamer:
    def __init__(self, store: Store, publisher: Callable[[], EventPublisher]) -> None:
        self._store = store
        self._publisher = publisher
        self.streams: dict[str, Stream] = {}

    async def call(self, provider: Provider, request: ModelRequest | Callable[[], ModelRequest],
                   stream: Stream) -> Reply:
        """Stream one reply into `stream`. Raises ProviderError, TimeoutError, or CancelledError;
        whatever arrived before is flushed to `stream` either way.

        When `request` is a callable, it is invoked immediately before each transmission (initial
        send and every retry after backoff) so privacy changes made while waiting are honored (SEC-02)."""
        self.streams[stream.message_id] = stream
        started = time.monotonic()
        calls: list[ToolCall] = []
        replay: Replay | None = None
        usage: Usage | None = None
        dropped = False
        drop_images = False
        cut = ""
        calls_complete = True
        try:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                attempt = 0
                compat_retries = 0
                while True:
                    replay = None
                    usage = None
                    cut = ""
                    calls_complete = True
                    current = request() if callable(request) else request
                    if callable(request):
                        current = replace(current, defer_compat_retry=True)
                    if dropped:
                        current = replace(current, tools=())
                    if drop_images:
                        current = replace(current, messages=without_images(current.messages))
                    try:
                        async with aclosing(provider.stream(current)) as events:
                            async for event in events:
                                if isinstance(event, TextDelta):
                                    stream.pending_text += event.text
                                    self._queue_flush(stream)
                                elif isinstance(event, ThinkingDelta):
                                    stream.pending_thinking += event.text
                                    self._queue_flush(stream)
                                elif isinstance(event, ToolCalled):
                                    calls.append(event.call)
                                elif isinstance(event, ReplayData):
                                    replay = event.replay
                                elif isinstance(event, Usage):
                                    usage = event
                                elif isinstance(event, Done):
                                    cut = event.cut
                                    calls_complete = event.calls_complete
                                    break
                        break
                    except CompatibilityFallback as e:
                        produced = stream.chunk > 0 or stream.pending_text or stream.pending_thinking or calls
                        if produced or compat_retries >= 2:
                            raise
                        compat_retries += 1
                        log.warning("%s; rebuilding request for compatibility retry", e,
                                    extra={"task_id": stream.task_id})
                        continue
                    except ProviderError as e:
                        produced = stream.chunk > 0 or stream.pending_text or stream.pending_thinking or calls
                        if not produced and current.tools and _refuses_tools(e):
                            log.warning("%s; asking again without tools", e, extra={"task_id": stream.task_id})
                            dropped = True
                            continue
                        if not produced and any(t.images for t in current.messages) and _refuses_images(e):
                            log.warning("%s; asking again without pictures", e, extra={"task_id": stream.task_id})
                            drop_images = True
                            continue
                        attempt += 1
                        asked = e.details.get("retry_after")
                        if not e.retryable or produced or attempt >= MAX_ATTEMPTS or (asked or 0) > MAX_RETRY_WAIT_S:
                            raise
                        # Back off, and at least as long as the provider asked (§8.2: honor Retry-After).
                        delay = max(RETRY_BASE_S * (3 ** (attempt - 1)) * random.uniform(0.8, 1.2), asked or 0.0)
                        log.warning("%s; retrying in %.1f s (attempt %d of %d)", e, delay, attempt + 1, MAX_ATTEMPTS,
                                    extra={"task_id": stream.task_id})
                        await asyncio.sleep(delay)
        finally:
            self.flush(stream)
            self.streams.pop(stream.message_id, None)
        return Reply(stream.text, stream.thinking, calls, replay, usage, int((time.monotonic() - started) * 1000),
                     tools_dropped=dropped, cut=cut, calls_complete=calls_complete)

    def _queue_flush(self, stream: Stream) -> None:
        if stream.flush_handle is None:
            stream.flush_handle = asyncio.get_running_loop().call_later(DELTA_COALESCE_S, self.flush, stream)

    def flush(self, stream: Stream) -> None:
        if stream.flush_handle is not None:
            stream.flush_handle.cancel()
            stream.flush_handle = None
        if not stream.pending_text and not stream.pending_thinking:
            return
        text, thinking = stream.pending_text, stream.pending_thinking
        stream.pending_text = stream.pending_thinking = ""
        stream.text += text
        stream.thinking += thinking
        stream.chunk += 1
        self._publisher().publish_ephemeral(Envelope(
            type="message.delta", event_id=new_id(), epoch=self._store.epoch, at=iso_now(), required=False,
            conversation_id=stream.conversation_id, task_id=stream.task_id,
            payload={"message_id": stream.message_id, "chunk": stream.chunk, "text": text, "thinking": thinking}))
        size = len(stream.text) + len(stream.thinking)
        if size - stream.draft_len >= DRAFT_EVERY_CHARS or time.monotonic() - stream.draft_at >= DRAFT_EVERY_S:
            repo.save_draft(self._store, stream.turn_id, stream.text, stream.thinking, stream.chunk)
            stream.draft_at = time.monotonic()
            stream.draft_len = size


_NO_TOOLS = re.compile(r"(does not|doesn't|do not|not) support (tools|tool use|tool calling|function calling)"
                       r"|(tools|tool use|function calling) (is|are) not (supported|enabled|available)", re.IGNORECASE)


_NO_IMAGES = re.compile(r"image|vision|multimodal|image_url|inline_data", re.IGNORECASE)


def _refuses_images(e: ProviderError) -> bool:
    """A model that can't see images rejects a request carrying one with a 400-class error naming it."""
    return e.status in (400, 404, 415, 422) and _NO_IMAGES.search(e.message) is not None


def _refuses_tools(e: ProviderError) -> bool:
    """A model that can't use tools says so in a 400-class error. Only that: an error that merely
    mentions tools (a schema the provider rejects) must surface, not quietly drop the tools."""
    return e.status in (400, 404, 422) and _NO_TOOLS.search(e.message) is not None
