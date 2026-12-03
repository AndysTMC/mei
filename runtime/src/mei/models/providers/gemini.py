"""Google Gemini adapter (`streamGenerateContent?alt=sse`). The key goes in a header, never the URL.

Function calls arrive whole, each part possibly carrying a thought signature that Gemini 3
requires back on the same part in the next request. Results for one turn go back in one content.
"""

import json
import re
from collections.abc import AsyncGenerator
from urllib.parse import quote

import httpx

from mei.models.base import (ChatTurn, Cut, Done, IncompleteResponse, ModelEvent, ModelProvider, ModelRequest,
                             ProviderError, TextDelta, ThinkingDelta, ToolCall, ToolCalled, Usage, arguments_object,
                             cut_of, tool_groups)
from mei.models.transport.http import error_message, first_int, loads, stream_post

_THOUGHT_SUMMARIES = re.compile(r"^gemini-(?:2\.5|3(?:\.|-))")


class GeminiProvider(ModelProvider):
    def __init__(self, client: httpx.AsyncClient, *, label: str, base_url: str, model: str,
                 headers: dict[str, str] | None = None) -> None:
        if not model:
            raise ProviderError(f"{label}: no model selected")
        self.label = label
        self.model = model
        self._client = client
        self._url = f"{base_url.rstrip('/')}/models/{quote(model, safe='')}:streamGenerateContent?alt=sse"
        self._headers = dict(headers or {})

    def body(self, request: ModelRequest) -> dict:
        system = [{"text": t.content} for t in request.messages if t.role == "system"]
        body: dict = {"contents": _contents([t for t in request.messages if t.role != "system"])}
        if system:
            body["systemInstruction"] = {"parts": system}
        if request.tools:
            body["tools"] = [{"functionDeclarations": [{"name": t.name, "description": t.description,
                                                        "parameters": t.parameters} for t in request.tools]}]
        if _THOUGHT_SUMMARIES.search(self.model.lower()):
            body["generationConfig"] = {"thinkingConfig": {"includeThoughts": True}}
        return body

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent]:
        finished = False  # Gemini marks the last chunk with a finishReason
        cut: Cut = ""
        calls: list[ToolCall] = []
        emitted_text = False
        block_reason = ""
        block_message = ""
        async for data in stream_post(self._client, self._url, self.body(request), self._headers, label=self.label):
            obj = loads(data)
            if obj is None:
                continue
            if obj.get("error"):
                raise ProviderError(f"{self.label}: {error_message(obj) or 'stream error'}")
            feedback = obj.get("promptFeedback")
            if isinstance(feedback, dict) and isinstance(feedback.get("blockReason"), str) and feedback["blockReason"]:
                block_reason = feedback["blockReason"]
                if isinstance(feedback.get("blockReasonMessage"), str):
                    block_message = feedback["blockReasonMessage"].strip()
            candidates = obj.get("candidates")
            if candidates is not None and not isinstance(candidates, list):
                raise ProviderError(f"{self.label}: unexpected response shape")
            for candidate in candidates or []:
                if not isinstance(candidate, dict):
                    raise ProviderError(f"{self.label}: unexpected response shape")
                finish_reason = candidate.get("finishReason")
                if isinstance(finish_reason, str) and finish_reason:
                    finished = True
                    cut = cut or cut_of(finish_reason, ("max_tokens",), (
                        "safety", "recitation", "blocklist", "prohibited_content", "spii", "image_safety"))
                content = candidate.get("content")
                if content is not None and not isinstance(content, dict):
                    raise ProviderError(f"{self.label}: unexpected response shape")
                parts = content.get("parts") if isinstance(content, dict) else None
                if parts is not None and not isinstance(parts, list):
                    raise ProviderError(f"{self.label}: unexpected response shape")
                for part in parts or []:
                    if not isinstance(part, dict):
                        continue
                    call = part.get("functionCall")
                    if isinstance(call, dict) and isinstance(call.get("name"), str) and call["name"]:
                        args = call.get("args") if isinstance(call.get("args"), dict) else {}
                        raw_id = call.get("id")
                        call_id = raw_id if isinstance(raw_id, str) and raw_id else f"call_{len(calls) + 1}"
                        raw_sig = part.get("thoughtSignature")
                        sig = raw_sig if isinstance(raw_sig, str) else ""
                        calls.append(ToolCall(call_id, call["name"], json.dumps(args), signature=sig))
                        continue
                    if not isinstance(part.get("text"), str) or not part["text"]:
                        continue
                    if part.get("thought") is True:
                        yield ThinkingDelta(part["text"])
                    else:
                        emitted_text = True
                        yield TextDelta(part["text"])
            usage = obj.get("usageMetadata")
            if isinstance(usage, dict):
                cand = first_int(usage, "candidatesTokenCount")
                thoughts = first_int(usage, "thoughtsTokenCount")
                output = (cand or 0) + (thoughts or 0) if (cand is not None or thoughts is not None) else None
                yield Usage(first_int(usage, "promptTokenCount"), output)
        if not finished and block_reason:
            if not emitted_text and not calls:
                detail = f" {block_message}" if block_message else ""
                yield TextDelta(f"Gemini blocked this request ({block_reason}).{detail}")
            yield Done("stop", "filtered")
            return
        if not finished:
            raise IncompleteResponse.of(self.label)
        if cut in ("length", "filtered") and calls:
            yield Done("stop", cut, calls_complete=False)
            return
        for call in calls:
            yield ToolCalled(call)
        yield Done("tool_calls" if calls else "stop", cut, calls_complete=True)


def _contents(turns: list[ChatTurn]) -> list[dict]:
    out: list[dict] = []
    for item in tool_groups(turns):
        if isinstance(item, list):
            out.append({"role": "user", "parts": [*(_function_response(t) for t in item),
                                                  *({"inline_data": {"mime_type": "image/png", "data": data}}
                                                    for t in item for data in t.images)]})
        elif item.role == "assistant":
            parts: list[dict] = [{"text": item.content}] if item.content else []
            for call in item.tool_calls:
                part: dict = {"functionCall": {"name": call.name, "args": arguments_object(call.arguments)}}
                if call.signature:
                    part["thoughtSignature"] = call.signature
                parts.append(part)
            out.append({"role": "model", "parts": parts or [{"text": ""}]})
        elif out and out[-1]["role"] == "user":
            out[-1]["parts"].append({"text": item.content})  # a steer right after tool results
        else:
            out.append({"role": "user", "parts": [{"text": item.content}]})
    return out


def _function_response(turn: ChatTurn) -> dict:
    key = "error" if turn.is_error else "result"
    return {"functionResponse": {"name": turn.name, "response": {key: turn.content}}}

