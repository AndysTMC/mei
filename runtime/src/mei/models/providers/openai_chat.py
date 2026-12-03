"""OpenAI-compatible Chat Completions adapter (streaming).

Serves OpenAI, Groq, Mistral, OpenRouter, DeepSeek, Fireworks, NVIDIA, llama.cpp, LM Studio, and
custom URLs. Reasoning is separated from the answer by `StreamNormalizer`, whatever shape the
provider uses. Tool calls arrive as fragments keyed by `index` and are assembled here.
"""

import json
from collections.abc import AsyncGenerator

import httpx

from mei.models.base import (ChatTurn, CompatibilityFallback, Cut, Done, IncompleteResponse, ModelEvent, ModelProvider,
                             ModelRequest, ProviderError, Replay, ReplayData, TextDelta, ThinkingDelta, ToolCall,
                             ToolCalled, Usage, cut_of, replay_for)
from mei.models.providers.openai_normalize import StreamNormalizer
from mei.models.transport.http import error_message, first_int, loads, stream_post

__all__ = ["OpenAIChatProvider"]
WIRE = "openai_chat"


class OpenAIChatProvider(ModelProvider):
    def __init__(self, client: httpx.AsyncClient, *, label: str, url: str, model: str,
                 headers: dict[str, str] | None = None, extra_body: dict | None = None,
                 echo_reasoning: bool = False, include_usage: bool = False) -> None:
        """`echo_reasoning`: send a tool-calling turn's reasoning back as `reasoning_content` (DeepSeek
        requires it within one question; other providers reject the unknown field).
        `include_usage`: ask streaming Chat Completions for final token counts (`stream_options`)."""
        if not url.startswith(("https://", "http://")):
            raise ProviderError(f"{label}: endpoint must be an http(s) URL")
        if not model:
            raise ProviderError(f"{label}: no model selected")
        self.label = label
        self.model = model
        self._client = client
        self._url = url
        self._headers = dict(headers or {})
        self._extra = dict(extra_body or {})
        self._echo_reasoning = echo_reasoning
        self._include_usage = include_usage

    def body(self, request: ModelRequest) -> dict:
        body = {"model": self.model, "stream": True, "messages": self._messages(request.messages), **self._extra}
        if self._include_usage and "stream_options" not in body:
            body["stream_options"] = {"include_usage": True}
        if request.tools:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                               "parameters": t.parameters}} for t in request.tools]
        return body

    def _messages(self, turns: list[ChatTurn]) -> list[dict]:
        """A tool message carries text only: pictures follow the run of results as a user message."""
        out: list[dict] = []
        pictures: list[str] = []
        for turn in turns:
            if turn.role != "tool" and pictures:
                if turn.role == "user":
                    # Merge with the following user steer so strict-alternation providers never see user→user.
                    out.append(_pictures_message(pictures, extra_text=turn.content))
                    pictures = []
                    continue
                out.append(_pictures_message(pictures))
                pictures = []
            out.append(self._message(turn))
            if turn.role == "tool" and turn.images:
                pictures += turn.images
        if pictures:
            out.append(_pictures_message(pictures))
        return out

    def _message(self, turn: ChatTurn) -> dict:
        if turn.role == "tool":
            return {"role": "tool", "tool_call_id": turn.tool_call_id, "content": turn.content}
        if turn.role != "assistant" or not turn.tool_calls:
            return {"role": turn.role, "content": turn.content}
        message: dict = {"role": "assistant", "content": turn.content or None,
                         "tool_calls": [{"id": c.id, "type": "function",
                                         "function": {"name": c.name, "arguments": c.arguments}}
                                        for c in turn.tool_calls]}
        replay = replay_for(turn, WIRE) or {}
        if replay.get("reasoning_details"):
            message["reasoning_details"] = replay["reasoning_details"]
        if self._echo_reasoning and replay.get("reasoning_content"):
            message["reasoning_content"] = replay["reasoning_content"]
        return message

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent]:
        emitted = False
        try:
            async for event in self._stream_once(request):
                emitted = True
                yield event
        except ProviderError as e:
            if not emitted and self._include_usage and "stream_options" in e.message.lower():
                # Some compatible endpoints reject stream_options on HTTP 400; fall back cleanly.
                self._include_usage = False
                if request.defer_compat_retry:
                    raise CompatibilityFallback(e.message, retryable=True, status=e.status,
                                                details=e.details) from None
                async for event in self._stream_once(request):
                    yield event
                return
            raise

    async def _stream_once(self, request: ModelRequest) -> AsyncGenerator[ModelEvent]:
        normalizer = StreamNormalizer()
        calls = CallAssembler()
        details: list[dict] = []
        reasoning = ""  # DeepSeek's `reasoning_content`, exactly as sent
        finished = False  # `[DONE]` or a finish_reason; without either the reply may be cut off
        cut: Cut = ""
        async for data in stream_post(self._client, self._url, self.body(request), self._headers, label=self.label):
            if data.strip() == "[DONE]":
                finished = True
                break
            obj = loads(data)
            if obj is None:
                continue
            if obj.get("error"):
                raise ProviderError(f"{self.label}: {error_message(obj) or 'stream error'}")
            choices = obj.get("choices")
            if choices is not None and not isinstance(choices, list):
                raise ProviderError(f"{self.label}: unexpected response shape")
            for choice in choices or []:
                if not isinstance(choice, dict):
                    raise ProviderError(f"{self.label}: unexpected response shape")
                finish_reason = choice.get("finish_reason")
                if isinstance(finish_reason, str) and finish_reason:
                    finished = True
                    cut = cut or cut_of(finish_reason, ("length",), ("content_filter",))
                delta = choice.get("delta")
                if delta is not None and not isinstance(delta, dict):
                    raise ProviderError(f"{self.label}: unexpected response shape")
                delta = delta or {}
                calls.feed(delta.get("tool_calls"))
                merge_reasoning_details(details, delta.get("reasoning_details"))
                if isinstance(delta.get("reasoning_content"), str):
                    reasoning += delta["reasoning_content"]
            usage = obj.get("usage")
            if isinstance(usage, dict):
                yield Usage(first_int(usage, "prompt_tokens", "input_tokens"),
                            first_int(usage, "completion_tokens", "output_tokens"))
            text, thinking = normalizer.consume(obj)
            if thinking:
                yield ThinkingDelta(thinking)
            if text:
                yield TextDelta(text)
        text, thinking = normalizer.flush()
        if thinking:
            yield ThinkingDelta(thinking)
        if text:
            yield TextDelta(text)
        if not finished:
            raise IncompleteResponse.of(self.label)
        raw_calls = calls.calls()
        # REL-04: discard unconfirmed/incomplete tool calls on length or safety-filter cuts;
        # keep visible partial prose and signal incomplete calls in Done.
        if cut in ("length", "filtered") and raw_calls:
            yield Done("stop", cut, calls_complete=False)
            return
        assembled = raw_calls
        for call in assembled:
            yield ToolCalled(call)
        if assembled and (details or (self._echo_reasoning and reasoning)):
            replay: dict = {}
            if details:
                replay["reasoning_details"] = details
            if self._echo_reasoning and reasoning:
                replay["reasoning_content"] = reasoning
            yield ReplayData(Replay(WIRE, replay))
        yield Done("tool_calls" if assembled else "stop", cut, calls_complete=True)


class CallAssembler:
    """Joins streamed tool-call fragments. Fragments name their call by `index`; some providers
    send whole calls without one, which then count by position."""

    def __init__(self) -> None:
        self._slots: dict[object, dict] = {}
        self._anon = 0

    def feed(self, fragments: object) -> None:
        if not isinstance(fragments, list):
            return
        for fragment in fragments:
            if not isinstance(fragment, dict):
                continue
            function = fragment.get("function")
            if not isinstance(function, dict):
                function = {}
            if isinstance(fragment.get("index"), int):
                key: object = fragment["index"]
            elif isinstance(fragment.get("id"), str) and fragment["id"]:
                key = fragment["id"]
            elif (isinstance(function.get("name"), str) and function["name"]) or not self._slots:
                self._anon += 1
                key = ("anon", self._anon)
            else:
                key = next(reversed(self._slots))
            slot = self._slots.setdefault(key, {"id": "", "name": "", "arguments": ""})
            if isinstance(fragment.get("id"), str) and fragment["id"]:
                slot["id"] = fragment["id"]
            if isinstance(function.get("name"), str) and function["name"]:
                slot["name"] = function["name"]
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                slot["arguments"] += arguments
            elif isinstance(arguments, dict):
                slot["arguments"] = json.dumps(arguments)

    def calls(self) -> list[ToolCall]:
        return [ToolCall(slot["id"] or f"call_{n}", slot["name"], slot["arguments"] or "{}")
                for n, slot in enumerate(self._slots.values(), start=1) if slot["name"]]


def merge_reasoning_details(acc: list[dict], items: object) -> None:
    """OpenRouter streams reasoning details in pieces; it wants them back whole on the next request."""
    if not isinstance(items, list):
        return
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        index = item.get("index", position)
        target = next((d for d in acc if d["index"] == index and d.get("type") == item.get("type")), None)
        if target is None:
            acc.append({**item, "index": index})
            continue
        for key, value in item.items():
            if key in ("text", "summary", "data") and isinstance(value, str):
                prev = target.get(key)
                target[key] = (prev if isinstance(prev, str) else "") + value
            elif value is not None and key != "index":
                target[key] = value


def _pictures_message(pictures: list[str], *, extra_text: str = "") -> dict:
    parts: list[dict] = [
        {"type": "text", "text": "The picture desktop_observe took, as described in its result above."},
        *({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}} for data in pictures),
    ]
    if extra_text:
        parts.append({"type": "text", "text": extra_text})
    return {"role": "user", "content": parts}
