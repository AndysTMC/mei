"""Anthropic Messages API adapter (streaming).

Tool results for one assistant turn go back in a single user message. Thinking blocks (with their
signatures) are returned as replay data: the API requires them before the `tool_use` blocks of the
turn being continued.
"""

import json
import re
from collections.abc import AsyncGenerator

import httpx

from mei.models.base import (ChatTurn, Cut, Done, IncompleteResponse, ModelEvent, ModelProvider, ModelRequest,
                             ProviderError, Replay, ReplayData, TextDelta, ThinkingDelta, ToolCall, ToolCalled, Usage,
                             arguments_object, cut_of, replay_for, tool_groups)
from mei.models.transport.http import error_message, first_int, loads, stream_post

MAX_TOKENS = 16384
WIRE = "anthropic"
_ADAPTIVE_THINKING = re.compile(r"(?:opus-4-[678]|sonnet-4-6|fable-5|sonnet-5|mythos-5)")


class AnthropicProvider(ModelProvider):
    def __init__(self, client: httpx.AsyncClient, *, label: str, url: str, model: str,
                 headers: dict[str, str] | None = None) -> None:
        if not model:
            raise ProviderError(f"{label}: no model selected")
        self.label = label
        self.model = model
        self._client = client
        self._url = url
        self._headers = {**(headers or {}), "anthropic-version": "2023-06-01"}

    def body(self, request: ModelRequest) -> dict:
        system = "\n\n".join(t.content for t in request.messages if t.role == "system")
        body = {"model": self.model, "max_tokens": MAX_TOKENS, "stream": True,
                "messages": _messages([t for t in request.messages if t.role != "system"])}
        if system:
            body["system"] = system
        if request.tools:
            body["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                             for t in request.tools]
        if _ADAPTIVE_THINKING.search(self.model.lower()):
            body["thinking"] = {"type": "adaptive", "display": "summarized"}
        return body

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent]:
        input_tokens = None
        finished = False
        cut: Cut = ""
        blocks: dict[int, dict] = {}  # by content block index, in arrival order
        async for data in stream_post(self._client, self._url, self.body(request), self._headers, label=self.label):
            event = loads(data)
            if event is None:
                continue
            kind = event.get("type")
            if kind == "error":
                raise ProviderError(f"{self.label}: {error_message(event) or 'stream error'}",
                                    retryable=_overloaded(event))
            if kind == "message_start":
                msg = _expect_dict(event.get("message"), self.label)
                usage = _expect_dict(msg.get("usage"), self.label)
                input_tokens = first_int(usage, "input_tokens")
            elif kind == "content_block_start":
                block = _expect_dict(event.get("content_block"), self.label)
                if block and isinstance(event.get("index"), int):
                    blocks[event["index"]] = {**block, "partial_json": "", "stopped": False}
            elif kind == "content_block_stop":
                index = event.get("index")
                if isinstance(index, int) and index in blocks:
                    blocks[index]["stopped"] = True
            elif kind == "content_block_delta":
                delta = _expect_dict(event.get("delta"), self.label)
                index = event.get("index")
                block = blocks.get(index) if isinstance(index, int) else None
                for out_ev in _apply_block_delta(delta, block):
                    yield out_ev
            elif kind == "message_delta":
                delta = _expect_dict(event.get("delta"), self.label)
                stop_reason = delta.get("stop_reason")
                cut = cut or cut_of(stop_reason if isinstance(stop_reason, str) else None, ("max_tokens",), ("refusal",))
                usage = _expect_dict(event.get("usage"), self.label)
                yield Usage(input_tokens, first_int(usage, "output_tokens"))
            elif kind == "message_stop":
                finished = True
                break
        if not finished:
            raise IncompleteResponse.of(self.label)
        tool_blocks = [(i, b) for i, b in blocks.items() if b.get("type") == "tool_use" and b.get("name")]
        # REL-04: discard unconfirmed/incomplete tool_use blocks when cut by max_tokens/refusal or unclosed.
        if (cut in ("length", "filtered") or any(not b.get("stopped") for _, b in tool_blocks)) and tool_blocks:
            yield Done("stop", cut, calls_complete=False)
            return
        calls = [ToolCall(b.get("id") or f"toolu_{i}", b.get("name") or "", _tool_arguments(b))
                 for i, b in tool_blocks]
        for call in calls:
            yield ToolCalled(call)
        reasoning = [_reasoning_block(b) for b in blocks.values() if b.get("type") in ("thinking", "redacted_thinking")]
        if calls and reasoning:
            yield ReplayData(Replay(WIRE, {"blocks": reasoning}))
        yield Done("tool_calls" if calls else "stop", cut, calls_complete=True)


def _expect_dict(value: object, label: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProviderError(f"{label}: unexpected response shape")
    return value


def _apply_block_delta(delta: dict, block: dict | None) -> list[ModelEvent]:
    delta_type = delta.get("type")
    if delta_type == "text_delta" and isinstance(delta.get("text"), str) and delta["text"]:
        return [TextDelta(delta["text"])]
    if delta_type == "thinking_delta" and isinstance(delta.get("thinking"), str) and delta["thinking"]:
        if block is not None:
            prev = block.get("thinking")
            block["thinking"] = (prev if isinstance(prev, str) else "") + delta["thinking"]
        return [ThinkingDelta(delta["thinking"])]
    if block is not None and delta_type == "signature_delta" and isinstance(delta.get("signature"), str):
        prev = block.get("signature")
        block["signature"] = (prev if isinstance(prev, str) else "") + delta["signature"]
    elif block is not None and delta_type == "input_json_delta" and isinstance(delta.get("partial_json"), str):
        block["partial_json"] += delta["partial_json"]
    return []


def _tool_arguments(block: dict) -> str:
    if block.get("partial_json"):
        return block["partial_json"]
    if isinstance(block.get("input"), dict) and block["input"]:
        return json.dumps(block["input"])
    return "{}"


def _reasoning_block(block: dict) -> dict:
    if block["type"] == "redacted_thinking":
        return {"type": "redacted_thinking", "data": block.get("data", "")}
    return {"type": "thinking", "thinking": block.get("thinking", ""), "signature": block.get("signature", "")}


def _messages(turns: list[ChatTurn]) -> list[dict]:
    out: list[dict] = []
    for item in tool_groups(turns):
        if isinstance(item, list):
            out.append({"role": "user", "content": [_tool_result(t) for t in item]})
        elif item.role == "assistant":
            out.append({"role": "assistant", "content": _assistant_content(item)})
        elif out and out[-1]["role"] == "user":
            # A message after tool results (the user steering mid-task) joins them: roles alternate.
            previous = out[-1]["content"]
            blocks = previous if isinstance(previous, list) else [{"type": "text", "text": previous}]
            out[-1]["content"] = [*blocks, {"type": "text", "text": item.content}]
        else:
            out.append({"role": "user", "content": item.content})
    return out


def _assistant_content(turn: ChatTurn) -> str | list[dict]:
    replay = replay_for(turn, WIRE) or {}
    if not turn.tool_calls and not replay:
        return turn.content or " "
    blocks = list(replay.get("blocks", []))
    if turn.content:
        blocks.append({"type": "text", "text": turn.content})
    blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": arguments_object(c.arguments)}
               for c in turn.tool_calls]
    return blocks


def _tool_result(turn: ChatTurn) -> dict:
    content: str | list[dict] = turn.content
    if turn.images:
        content = [{"type": "text", "text": turn.content},
                   *({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}
                     for data in turn.images)]
    block = {"type": "tool_result", "tool_use_id": turn.tool_call_id, "content": content}
    if turn.is_error:
        block["is_error"] = True
    return block


def _overloaded(event: dict) -> bool:
    err = event.get("error")
    return isinstance(err, dict) and err.get("type") in ("overloaded_error", "rate_limit_error", "api_error")
