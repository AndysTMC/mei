"""Ollama native chat adapter (`/api/chat`, NDJSON). Errors arrive as `{"error": …}` lines.

Tool calls arrive whole, with arguments as an object; results go back as `tool` messages named
by `tool_name`.
"""

import json
from collections.abc import AsyncGenerator

import httpx

from mei.models.base import (ChatTurn, CompatibilityFallback, Cut, Done, IncompleteResponse, ModelEvent, ModelProvider,
                             ModelRequest, ProviderError, TextDelta, ThinkingDelta, ToolCall, ToolCalled, Usage,
                             arguments_object, cut_of)
from mei.models.transport.http import error_message, first_int, loads, stream_post


class OllamaProvider(ModelProvider):
    def __init__(self, client: httpx.AsyncClient, *, label: str, url: str, model: str,
                 headers: dict[str, str] | None = None) -> None:
        if not model:
            raise ProviderError(f"{label}: no model selected")
        self.label = label
        self.model = model
        self._client = client
        self._url = url
        self._headers = dict(headers or {})
        self._supports_think = True

    def body(self, request: ModelRequest, *, think: bool | None = None) -> dict:
        use_think = self._supports_think if think is None else think
        body: dict = {"model": self.model, "stream": True, "messages": [_message(t) for t in request.messages]}
        if use_think:
            body["think"] = "medium" if "gpt-oss" in self.model.lower() else True
        if request.tools:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                               "parameters": t.parameters}} for t in request.tools]
        return body

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent]:
        emitted = False
        try:
            async for event in self._stream_once(request, think=self._supports_think):
                emitted = True
                yield event
        except ProviderError as e:
            if not emitted and self._supports_think and e.status == 400 and "think" in str(e).lower():
                self._supports_think = False
                if request.defer_compat_retry:
                    raise CompatibilityFallback(e.message, retryable=True, status=e.status,
                                                details=e.details) from None
                async for event in self._stream_once(request, think=False):
                    yield event
                return
            raise

    async def _stream_once(self, request: ModelRequest, *, think: bool) -> AsyncGenerator[ModelEvent]:
        finished = False
        cut: Cut = ""
        calls: list[ToolCall] = []
        async for line in stream_post(self._client, self._url, self.body(request, think=think), self._headers,
                                      label=self.label, framing="ndjson"):
            obj = loads(line)
            if obj is None:
                continue
            if obj.get("error"):
                raise ProviderError(f"{self.label}: {error_message(obj) or obj['error']}")
            message = obj.get("message")
            if message is not None and not isinstance(message, dict):
                raise ProviderError(f"{self.label}: unexpected response shape")
            message = message or {}
            if isinstance(message.get("thinking"), str) and message["thinking"]:
                yield ThinkingDelta(message["thinking"])
            if isinstance(message.get("content"), str) and message["content"]:
                yield TextDelta(message["content"])
            tool_calls = message.get("tool_calls")
            if tool_calls is not None and not isinstance(tool_calls, list):
                raise ProviderError(f"{self.label}: unexpected response shape")
            for call in tool_calls or []:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict) and isinstance(function.get("name"), str) and function["name"]:
                    arguments = function.get("arguments")
                    text = arguments if isinstance(arguments, str) else json.dumps(arguments or {})
                    raw_id = call.get("id")
                    call_id = raw_id if isinstance(raw_id, str) and raw_id else f"call_{len(calls) + 1}"
                    calls.append(ToolCall(call_id, function["name"], text))
            if obj.get("done"):
                finished = True
                cut = cut_of(obj.get("done_reason"), ("length",), ())
                yield Usage(first_int(obj, "prompt_eval_count"), first_int(obj, "eval_count"))
                break
        if not finished:
            raise IncompleteResponse.of(self.label)
        if cut in ("length", "filtered") and calls:
            yield Done("stop", cut, calls_complete=False)
            return
        for call in calls:
            yield ToolCalled(call)
        yield Done("tool_calls" if calls else "stop", cut, calls_complete=True)


def _message(turn: ChatTurn) -> dict:
    if turn.role == "tool":
        message = {"role": "tool", "content": turn.content, "tool_name": turn.name}
        return {**message, "images": list(turn.images)} if turn.images else message
    message: dict = {"role": turn.role, "content": turn.content}
    if turn.tool_calls:
        message["tool_calls"] = [{"function": {"name": c.name, "arguments": arguments_object(c.arguments)}}
                                 for c in turn.tool_calls]
    return message
