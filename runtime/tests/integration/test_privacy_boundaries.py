"""Wave 4A security and privacy boundary regression tests (SEC-01 through SEC-06)."""

import asyncio
import datetime
import json

import httpx
from agent_harness import Harness, call, put, turn
from mei.agent.context import assembler as context
from mei.agent.context import streaming
from mei.domain.states import TaskState
from mei.protocol import MemoryPatch, Privacy, ProviderConfig, UpdateConfigArgs, UpdateMemoryArgs
from mei.models.base import (Done, ModelRequest, ProviderError, Replay, ReplayData, TextDelta, ThinkingDelta,
                                ToolCall, ToolCalled, Usage)
from mei.memory.store import agent, memory as mem, repo


def _set_cloud_files(h: Harness, cloud_files: str) -> None:
    rev, cfg = repo.get_config(h.store)
    updated = json.loads(json.dumps({
        "active": cfg.active,
        "providers": {k: {"model": v.model, "url": v.url, "mode": v.mode, "thinking": v.thinking,
                          "reasoning_effort": v.reasoning_effort, "options": v.options}
                      for k, v in cfg.providers.items()},
        "privacy": {"conversation_retention_days": cfg.privacy.conversation_retention_days, "cloud_files": cloud_files},
        "approvals": {"preset": cfg.approvals.preset},
        "clients": {"external_input": cfg.clients.external_input},
        "memory": {"enabled": cfg.memory.enabled, "auto_save": cfg.memory.auto_save},
    }))
    h.engine.update_config(UpdateConfigArgs(
        revision=rev,
        config=repo.msgspec.convert(updated, type(cfg)),
    ))


# ── SEC-01: Approval consent must bind to cloud disclosure ────────────────────


async def test_sec01_never_to_pointed_while_card_open_reasks_with_cloud_wording(tmp_path):
    """A card shown under cloud_files=never omits cloud wording; switching to pointed before
    approval must re-ask with explicit cloud disclosure before sending file content."""
    h = Harness(tmp_path, cloud=True, cloud_files="never",
                script=[turn(call("fs_read_text", path="~/Documents/.env")), {"text": "Done."}])
    put(h.env, "~/Documents/.env", "SECRET_VALUE=NEVER-TO-POINTED")

    r = h.submit("check my settings")
    assert await h.until(r["task_id"]) == TaskState.WAITING_APPROVAL

    first_approval = h.approval(r["task_id"])
    assert first_approval is not None
    first_card = json.loads(first_approval["card"])
    assert first_card["disclosure"]["discloses"] is False
    assert first_card["disclosure"]["content"] is False
    assert not any("sent to" in eff for eff in first_card["effects"])
    assert "Sends data off this computer" not in first_card["effects"]

    # Switch cloud_files from Never -> Pointed while the first card is still open.
    _set_cloud_files(h, "pointed")
    h.approve(r["task_id"])

    # Accepting the local-only card must NOT send the file; it must re-ask with cloud disclosure.
    assert await h.until(r["task_id"]) == TaskState.WAITING_APPROVAL
    assert all("NEVER-TO-POINTED" not in t["content"] for req in h.requests() for t in req["turns"])

    second_approval = h.approval(r["task_id"])
    assert second_approval is not None
    assert second_approval["id"] != first_approval["id"]
    second_card = json.loads(second_approval["card"])
    assert second_card["disclosure"]["discloses"] is True
    assert second_card["disclosure"]["content"] is True
    assert second_card["disclosure"]["off_machine"] is True
    assert "Sends data off this computer" in second_card["effects"]
    assert any("sent to Fake" in eff for eff in second_card["effects"])

    # Approving the second card (which disclosed cloud transfer) completes and sends the file.
    h.approve(r["task_id"])
    assert await h.until(r["task_id"]) == TaskState.COMPLETED
    assert any("NEVER-TO-POINTED" in t["content"] for t in h.requests()[-1]["turns"])


async def test_sec01_never_to_always_while_card_open_reasks_before_sending(tmp_path):
    """Switching cloud_files from Never -> Always while a local-only card is open must re-ask
    with cloud transfer wording rather than silently sending under the old card."""
    h = Harness(tmp_path, cloud=True, cloud_files="never",
                script=[turn(call("fs_read_text", path="~/Documents/.env")), {"text": "Done."}])
    put(h.env, "~/Documents/.env", "SECRET_VALUE=NEVER-TO-ALWAYS")

    r = h.submit("check my settings")
    assert await h.until(r["task_id"]) == TaskState.WAITING_APPROVAL
    first_approval = h.approval(r["task_id"])
    assert first_approval is not None
    assert json.loads(first_approval["card"])["disclosure"]["content"] is False

    _set_cloud_files(h, "always")
    h.approve(r["task_id"])

    # Must re-ask with a fresh card disclosing that read content goes to the cloud provider.
    assert await h.until(r["task_id"]) == TaskState.WAITING_APPROVAL
    assert all("NEVER-TO-ALWAYS" not in t["content"] for req in h.requests() for t in req["turns"])

    second_approval = h.approval(r["task_id"])
    assert second_approval is not None
    assert second_approval["id"] != first_approval["id"]
    second_card = json.loads(second_approval["card"])
    assert second_card["disclosure"]["content"] is True
    assert any("sent to Fake" in eff for eff in second_card["effects"])

    h.approve(r["task_id"])
    assert await h.until(r["task_id"]) == TaskState.COMPLETED
    assert any("NEVER-TO-ALWAYS" in t["content"] for t in h.requests()[-1]["turns"])


async def test_sec01_pointed_to_never_while_card_open_withholds_file_from_cloud(tmp_path):
    """Switching cloud_files from Pointed -> Never while a disclosure card is open narrows consent;
    the read may still finish locally, and its contents must NOT reach the cloud model."""
    h = Harness(tmp_path, cloud=True, cloud_files="pointed",
                script=[turn(call("fs_read_text", path="~/Music/secret.txt")), {"text": "Done."}])
    put(h.env, "~/Music/secret.txt", "SECRET-POINTED-TO-NEVER")

    r = h.submit("what's that song about the sea?")
    assert await h.until(r["task_id"]) == TaskState.WAITING_APPROVAL
    first_card = json.loads(h.approval(r["task_id"])["card"])
    assert first_card["disclosure"]["off_machine"] is True
    assert any("sent to Fake" in eff for eff in first_card["effects"])

    _set_cloud_files(h, "never")
    h.approve(r["task_id"])
    assert await h.until(r["task_id"]) == TaskState.COMPLETED
    assert all("SECRET-POINTED-TO-NEVER" not in t["content"] for req in h.requests() for t in req["turns"])


async def test_sec01_may_send_fails_closed_for_legacy_approval_without_disclosure_metadata(tmp_path):
    """context._may_send must not treat an arbitrary approval_id lacking disclosure metadata as
    proof of cloud consent under cloud_files=pointed."""
    h = Harness(tmp_path, cloud=True, cloud_files="pointed",
                script=[turn(call("fs_read_text", path="~/Music/secret.txt")), {"text": "Done."}])
    put(h.env, "~/Music/secret.txt", "LEGACY-SECRET")

    r = h.submit("read that song")
    assert await h.until(r["task_id"]) == TaskState.WAITING_APPROVAL
    approval = h.approval(r["task_id"])
    assert approval is not None
    h.approve(r["task_id"])
    assert await h.until(r["task_id"]) == TaskState.COMPLETED

    # Simulate a legacy approval card lacking the `disclosure` object.
    legacy_card = json.loads(approval["card"])
    legacy_card.pop("disclosure", None)
    with h.store.tx() as tx:
        tx.execute("UPDATE approvals SET card = ? WHERE id = ?", (json.dumps(legacy_card), approval["id"]))

    actions = agent.task_actions(h.store, r["task_id"])
    read_action = next(a for a in actions if a["capability"] == "fs.read_text")
    inputs = context.Inputs(
        h.store, h.env, h.engine.loop.d.registry, Privacy(cloud_files="pointed"),
        ProviderConfig(id="fake", options={"cloud": True}),
        datetime.datetime.now(datetime.UTC),
    )
    assert context._may_send(inputs, read_action, json.loads(read_action["result"])) is False


# ── SEC-02: Build/refresh privacy-filtered requests right before send & retry ─


async def test_sec02_local_only_memory_change_during_provider_lookup_never_leaves(tmp_path):
    """If a memory is switched to local_only while make_provider() is awaiting (e.g. keyring
    unlock), the outbound cloud request built after provider resolution must exclude it."""
    h = Harness(tmp_path, cloud=True, cloud_files="pointed", script=[{"text": "Hello."}])
    with h.store.tx() as tx:
        saved = mem.add_memory(tx, "My private account PIN is SEC02-SENTINEL-MEM",
                               provenance="user_stated", status="active", task_id=None, conversation_id=None)

    entered = asyncio.Event()
    release = asyncio.Event()
    real_make = h.engine.loop.d.make_provider

    async def slow_make(cfg):
        entered.set()
        await release.wait()
        return await real_make(cfg)

    h.engine.loop.d.make_provider = slow_make
    r = h.submit("what is my private account PIN?")
    await asyncio.wait_for(entered.wait(), timeout=5)

    # User marks the memory local_only while provider construction is still pending.
    h.engine.update_memory(
        UpdateMemoryArgs(command_id="mem-local-1", memory_id=saved["id"], patch=MemoryPatch(sensitivity="local_only")),
        from_shell=True,
    )
    release.set()

    assert await h.until(r["task_id"]) == TaskState.COMPLETED
    sent_payload = json.dumps(h.requests())
    assert "SEC02-SENTINEL-MEM" not in sent_payload


async def test_sec02_privacy_changes_during_retry_backoff_are_honored_before_resend(tmp_path, monkeypatch):
    """During transient-error backoff, tightening cloud_files to never and marking a memory
    local_only must both take effect on the rebuilt retry request."""
    monkeypatch.setattr(streaming, "RETRY_BASE_S", 0.05)

    h = Harness(tmp_path, cloud=True, cloud_files="pointed",
                script=[turn(call("fs_read_text", path="~/Documents/notes.txt")), {"text": "unused"}])
    put(h.env, "~/Documents/notes.txt", "SEC02-FILE-SENTINEL")
    with h.store.tx() as tx:
        saved = mem.add_memory(tx, "My secret token is SEC02-RETRY-MEM",
                               provenance="user_stated", status="active", task_id=None, conversation_id=None)

    seen_requests: list[ModelRequest] = []
    retry_waiting = asyncio.Event()
    second_ready = asyncio.Event()
    real_make = h.engine.loop.d.make_provider

    class RetryingCloudProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, req: ModelRequest):
            self.calls += 1
            seen_requests.append(req)
            if self.calls == 1:
                retry_waiting.set()
                raise ProviderError("temporary outage", retryable=True, status=503)
            yield TextDelta("Done.")
            yield Done()

    turn_num = 0
    retrying = RetryingCloudProvider()

    async def make_provider(cfg):
        nonlocal turn_num
        turn_num += 1
        if turn_num == 1:
            return await real_make(cfg)
        return retrying

    h.engine.loop.d.make_provider = make_provider

    # Pause sleep so we can mutate privacy settings deterministically mid-backoff.
    real_sleep = asyncio.sleep

    async def gated_sleep(delay: float) -> None:
        if retry_waiting.is_set():
            await asyncio.wait_for(second_ready.wait(), timeout=5)
            await real_sleep(0)
        else:
            await real_sleep(delay)

    monkeypatch.setattr(streaming.asyncio, "sleep", gated_sleep)

    r = h.submit("read notes.txt in Documents and check my secret token")
    await asyncio.wait_for(retry_waiting.wait(), timeout=5)

    # First attempt (failed with 503) had both file and memory; now tighten privacy during backoff.
    h.engine.update_memory(
        UpdateMemoryArgs(command_id="mem-local-2", memory_id=saved["id"], patch=MemoryPatch(sensitivity="local_only")),
        from_shell=True,
    )
    _set_cloud_files(h, "never")
    second_ready.set()

    assert await h.until(r["task_id"]) == TaskState.COMPLETED
    assert len(seen_requests) == 2
    first_req, retry_req = seen_requests
    assert any("SEC02-RETRY-MEM" in m.content for m in first_req.messages)
    assert any("SEC02-FILE-SENTINEL" in m.content for m in first_req.messages)
    assert all("SEC02-RETRY-MEM" not in m.content for m in retry_req.messages)
    assert all("SEC02-FILE-SENTINEL" not in m.content for m in retry_req.messages)


# ── SEC-03: Loopback/local HTTP requests bypass inherited environment proxies ─


async def test_sec03_loopback_urls_ignore_inherited_proxies_while_cloud_respects_them(monkeypatch):
    """Under HTTP_PROXY/HTTPS_PROXY/ALL_PROXY, make_clients() + select_client() must route IPv4,
    IPv6, and localhost URLs directly (trust_env=False) while cloud URLs use the proxy client."""
    import httpx
    from mei.models import factory
    from mei.models.transport import catalog as models
    from mei.models.transport.http import make_clients, select_client

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8443")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:1080")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    cloud_client, local_client = make_clients(user_agent="Mei-Test/1.0")
    async with cloud_client, local_client:
        loopback_urls = [
            "http://127.0.0.1:11434/api/chat",
            "http://[::1]:11434/api/chat",
            "http://localhost:8080/v1/chat/completions",
            "http://127.0.0.1:1234/v1/chat/completions",
        ]
        for url in loopback_urls:
            chosen = select_client(url, cloud=cloud_client, local=local_client)
            assert chosen is local_client
            # Direct client has zero proxy mounts; transport is a plain pool with no proxy URL.
            assert chosen._mounts == {}
            assert chosen._transport_for_url(httpx.URL(url)) is chosen._transport

        cloud_urls = [
            "https://api.openai.com/v1/chat/completions",
            "http://192.168.1.50:11434/api/chat",
        ]
        for url in cloud_urls:
            chosen = select_client(url, cloud=cloud_client, local=local_client)
            assert chosen is cloud_client
            # Proxy-aware client selects a mounted proxy transport rather than the default direct pool.
            assert chosen._transport_for_url(httpx.URL(url)) is not chosen._transport

        # Verify factory.build and models.list_models actually dispatch to local_client for loopback
        # and cloud_client for remote endpoints.
        local_hits: list[str] = []
        cloud_hits: list[str] = []

        def recorder(hits: list[str], body: dict) -> httpx.AsyncClient:
            def handler(request: httpx.Request) -> httpx.Response:
                hits.append(str(request.url))
                return httpx.Response(200, json=body)
            return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)

        mock_local = recorder(local_hits, {"models": [{"name": "llama3"}]})
        mock_cloud = recorder(cloud_hits, {"data": [{"id": "gpt-4o"}]})
        async with mock_local, mock_cloud:
            async def no_key(_pid: str) -> str:
                return ""

            async def fake_key(_pid: str) -> str:
                return "sk-test-1234567890"

            # Chat provider build: local Ollama/llama.cpp/LM Studio pick mock_local; OpenAI picks mock_cloud.
            for pid, url in [
                ("ollama", "http://127.0.0.1:11434/api/chat"),
                ("ollama", "http://[::1]:11434/api/chat"),
                ("llamacpp", "http://localhost:8080/v1/chat/completions"),
                ("lmstudio", "http://127.0.0.1:1234/v1/chat/completions"),
            ]:
                p = await factory.build(ProviderConfig(id=pid, model="m", url=url), mock_cloud, no_key,
                                        local_client=mock_local)
                assert p._client is mock_local  # type: ignore[attr-defined]

            cloud_p = await factory.build(ProviderConfig(id="openai", model="gpt-4o"), mock_cloud, fake_key,
                                          local_client=mock_local)
            assert cloud_p.inner._client is mock_cloud  # type: ignore[attr-defined]

            # ListModels: loopback hits mock_local, cloud hits mock_cloud.
            local_res = await models.list_models(mock_cloud, "ollama", url="http://localhost:11434/api/chat",
                                                 local_client=mock_local)
            assert local_res.models == ["llama3"]
            assert len(local_hits) == 1 and len(cloud_hits) == 0

            cloud_res = await models.list_models(mock_cloud, "openai", api_key="sk-test-1234567890",
                                                 local_client=mock_local)
            assert cloud_res.models == ["gpt-4o"]
            assert len(cloud_hits) == 1


# ── SEC-04: Stream credential scrubbing ──────────────────────────────────────


class _ScriptedStreamProvider:
    label = "ScriptedCloud"
    model = "gpt-test"

    def __init__(self, events: list) -> None:
        self._events = events

    async def stream(self, _request: ModelRequest):
        for event in self._events:
            yield event


async def test_sec04_split_secret_in_chat_completions_sse_is_scrubbed(tmp_path):
    """SEC-04: Two short SSE text deltas reconstructing the API key never leak into deltas or SQLite."""
    from mei.models import factory

    secret = "sk-sec04-fake-credential-8842"
    part1, part2 = secret[:14], secret[14:]
    sse = (
        f'data: {json.dumps({"choices": [{"delta": {"content": "Your key is " + part1}}]})}\n\n'
        f'data: {json.dumps({"choices": [{"delta": {"content": part2 + " (done)"}}]})}\n\n'
        f'data: {json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})}\n\n'
        f'data: {json.dumps({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})}\n\n'
        "data: [DONE]\n\n"
    ).encode()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        async def key_for(_pid: str) -> str:
            return secret

        h = Harness(tmp_path, cloud=True)
        h.engine.loop.d.make_provider = lambda _cfg: factory.build(
            ProviderConfig(id="openai", model="gpt-4o"), client, key_for)

        r = h.submit("hi")
        assert await h.until(r["task_id"]) == TaskState.COMPLETED

        # Neither ephemeral message.delta events nor persisted SQLite rows may contain the secret.
        for ev in h.rec.deltas:
            assert secret not in json.dumps(ev.payload)
        for ev in h.rec.events:
            assert secret not in json.dumps(ev.payload)

        msgs = repo.conversation_snapshot(h.store, r["conversation_id"])["messages"]
        assistant = [m for m in msgs if m["role"] == "assistant"][-1]
        assert secret not in assistant["content"]
        assert assistant["content"] == "Your key is [redacted] (done)"
        assert assistant["metadata"]["tokens"] == {"input": 10, "output": 5}


async def test_sec04_thinking_usage_ordinary_text_and_replay_scrubbing(tmp_path):
    """SEC-04: ThinkingDelta split secrets are scrubbed, ReplayData carrying secret is dropped,
    while Usage-only frames and ordinary short text pass through intact."""
    from mei.models.factory import KeyScrubbingProvider

    secret = "tok-sec04-super-secret-7731"

    # 1. Thinking split secret + ordinary short text + ReplayData containing secret.
    inner = _ScriptedStreamProvider([
        ThinkingDelta("thought " + secret[:10]),
        ThinkingDelta(secret[10:] + " end"),
        TextDelta("Short ok"),
        ReplayData(Replay("anthropic", {"thinking": [{"text": f"leaked {secret}", "signature": "sig"}]})),
        Usage(input_tokens=12, output_tokens=3),
        Done(),
    ])
    wrapped = KeyScrubbingProvider(inner, secret)

    async def make_provider(_cfg: ProviderConfig):
        return wrapped

    h = Harness(tmp_path, cloud=True)
    h.engine.loop.d.make_provider = make_provider

    r = h.submit("hi")
    assert await h.until(r["task_id"]) == TaskState.COMPLETED

    for ev in h.rec.deltas:
        assert secret not in json.dumps(ev.payload)
    msgs = repo.conversation_snapshot(h.store, r["conversation_id"])["messages"]
    assistant = [m for m in msgs if m["role"] == "assistant"][-1]
    assert assistant["content"] == "Short ok"
    assert assistant["thinking"] == "thought [redacted] end"
    # Replay carrying the reflected secret must be dropped rather than stored.
    row = h.store.conn.execute("SELECT replay FROM messages WHERE id = ?", (assistant["id"],)).fetchone()
    assert row["replay"] is None

    # 2. Usage-only frames pass through untouched without fabricating empty text deltas.
    usage_only = KeyScrubbingProvider(_ScriptedStreamProvider([Usage(input_tokens=4, output_tokens=2), Done()]), secret)
    seen = [ev async for ev in usage_only.stream(ModelRequest([]))]
    assert seen == [Usage(input_tokens=4, output_tokens=2), Done()]


async def test_sec04_tool_call_reflecting_credential_is_refused(tmp_path):
    """SEC-04: A structured ToolCalled reflecting the credential (raw or JSON-escaped) is refused,
    not executed, and never stored in tool_calls, batches, or replay."""
    from mei.models.factory import KeyScrubbingProvider

    secret = "sk-sec04-tool-reflect-9901"
    escaped = "\\u0073" + secret[1:]  # JSON unicode escape for leading 's'

    for label, args_json in [
        ("raw", json.dumps({"path": f"/tmp/{secret}.txt"})),
        ("escaped", f'{{"path": "/tmp/{escaped}.txt"}}'),
    ]:
        inner = _ScriptedStreamProvider([
            TextDelta("Let me check "),
            ReplayData(Replay("openai_chat", {"reasoning_content": f"using {secret}"})),
            ToolCalled(ToolCall(id="c1", name="fs_read_text", arguments=args_json)),
            Done("tool_calls"),
        ])
        wrapped = KeyScrubbingProvider(inner, secret)

        async def make_provider(_cfg: ProviderConfig, p=wrapped):
            return p

        h = Harness(tmp_path / label, cloud=True)
        h.engine.loop.d.make_provider = make_provider

        r = h.submit("hi")
        assert await h.until(r["task_id"]) == TaskState.FAILED

        task = repo.task(h.store, r["task_id"])
        assert "credential" in (task["error"] or "").lower()
        assert secret not in (task["error"] or "")
        assert agent.open_batch(h.store, r["task_id"]) is None
        assert h.store.conn.execute("SELECT count(*) FROM batches").fetchone()[0] == 0
        assert h.store.conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0
        for row in h.store.conn.execute("SELECT content, thinking, tool_calls, replay FROM messages").fetchall():
            for col in row:
                if col:
                    assert secret not in str(col)
        for ev in [*h.rec.events, *h.rec.deltas]:
            assert secret not in json.dumps(ev.payload)


# ── SEC-05: Cloud STT fencing on stop and screen lock ────────────────────────


def _make_voice_controller(tmp_path, cloud):
    from mei.protocol import VoiceSettings
    from mei.channels.voice.controller import VoiceController

    h = Harness(tmp_path, script=[{"text": "ok"}])
    emitted: list[tuple[str, dict]] = []
    sent: list[object] = []

    vc = VoiceController(h.engine, lambda kind, payload: emitted.append((kind, payload)),
                         lambda *_: [], tmp_path / "no-models", cloud=cloud, initially_locked=False)
    vc._settings = VoiceSettings(enabled=True, stt="groq", tts="piper")
    vc._proc = object()  # type: ignore[assignment]  # stand-in worker process identity

    async def fake_send(cmd):
        sent.append(cmd)

    async def noop():
        pass

    vc._send = fake_send
    vc._follow_mic_users = noop
    return h, vc, emitted, sent


async def test_sec05_queued_transcribe_before_stop_ack_never_reaches_cloud(tmp_path):
    """SEC-05: After hush(), a queued wire.Transcribe arriving before wire.Cancelled is dropped."""
    import numpy as np
    from mei.channels.voice import wire
    from mei.channels.voice.worker import remote

    calls: list[int] = []

    class FakeCloud:
        async def transcribe(self, _backend, audio):
            calls.append(len(audio))
            return "leaked transcript"

    _h, vc, _emitted, sent = _make_voice_controller(tmp_path, FakeCloud())
    vc.state, vc._session = "listening", "button"

    await vc.hush()
    assert any(isinstance(c, wire.CancelListen) for c in sent)

    # Worker had already queued a Transcribe before processing CancelListen.
    pcm = remote.pcm(np.ones(1600, dtype=np.float32) * 0.2)
    await vc._on_worker(wire.Transcribe(id="t1", pcm=pcm))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert calls == []
    assert not any(isinstance(c, wire.Transcript) for c in sent)


async def test_sec05_stopped_after_queue_and_in_flight_cancels_cloud_stt(tmp_path):
    """SEC-05: A cloud STT task already queued or in-flight is cancelled and fenced on hush()."""
    import numpy as np
    from mei.channels.voice import wire
    from mei.channels.voice.worker import remote

    entered = asyncio.Event()
    cancelled = asyncio.Event()
    calls: list[str] = []

    class SlowCloud:
        def __init__(self) -> None:
            self.block = False

        async def transcribe(self, _backend, _audio):
            calls.append("called")
            if self.block:
                entered.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            return "should not happen"

    cloud = SlowCloud()
    _h, vc, _emitted, sent = _make_voice_controller(tmp_path, cloud)
    pcm = remote.pcm(np.ones(1600, dtype=np.float32) * 0.2)

    # Case A: Transcribe queued on event loop, hush() runs before the coroutine starts.
    vc.state, vc._session = "listening", "button"
    await vc._on_worker(wire.Transcribe(id="t-queued", pcm=pcm))
    await vc.hush()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert calls == []
    assert not any(isinstance(c, wire.Transcript) for c in sent)

    # Ack the cancel so we can test Case B (in-flight cloud STT cancelled on hush).
    await vc._on_worker(wire.Cancelled())
    cloud.block = True
    vc.state, vc._session = "listening", "button"
    await vc._on_worker(wire.Transcribe(id="t-inflight", pcm=pcm))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await vc.hush()
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    await asyncio.sleep(0)
    assert not any(isinstance(c, wire.Transcript) for c in sent)


async def test_sec05_lock_fences_queued_and_inflight_cloud_stt(tmp_path):
    """SEC-05: Locking the screen drops queued Transcribe events and cancels in-flight cloud STT."""
    import numpy as np
    from mei.channels.voice import wire
    from mei.channels.voice.worker import remote

    entered = asyncio.Event()
    cancelled = asyncio.Event()
    calls: list[int] = []

    class BlockingCloud:
        async def transcribe(self, _backend, audio):
            calls.append(len(audio))
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    _h, vc, _emitted, sent = _make_voice_controller(tmp_path, BlockingCloud())
    pcm = remote.pcm(np.ones(1600, dtype=np.float32) * 0.2)

    # 1. Start in-flight cloud STT, then lock the screen -> cancelled immediately.
    vc.state, vc._session = "listening", "button"
    await vc._on_worker(wire.Transcribe(id="t-lock-1", pcm=pcm))
    await asyncio.wait_for(entered.wait(), timeout=2)
    await vc.set_locked(True)
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    assert len(calls) == 1
    assert not any(isinstance(c, wire.Transcript) for c in sent)

    # 2. A second Transcribe arrives while locked (before Suspend ack) -> never hits cloud.
    await vc._on_worker(wire.Transcribe(id="t-lock-2", pcm=pcm))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(calls) == 1
    assert not any(isinstance(c, wire.Transcript) for c in sent)


async def test_sec05_relisten_uses_fresh_generation_and_preserves_local_fallback(tmp_path):
    """SEC-05: After stop/unlock, relistening runs cloud STT on the new generation and still
    returns error replies for local fallback when cloud STT fails."""
    import numpy as np
    from mei.channels.voice import wire
    from mei.channels.voice.worker import remote
    from mei.channels.voice.audio.types import VoiceError

    class ToggleCloud:
        def __init__(self) -> None:
            self.fail = False
            self.calls = 0

        async def transcribe(self, _backend, _audio):
            self.calls += 1
            if self.fail:
                raise VoiceError("cloud speech", "offline")
            return "fresh utterance"

    cloud = ToggleCloud()
    _h, vc, _emitted, sent = _make_voice_controller(tmp_path, cloud)
    pcm = remote.pcm(np.ones(1600, dtype=np.float32) * 0.2)

    # Stop + cancel ack, then relisten -> fresh generation succeeds.
    vc.state, vc._session = "listening", "button"
    await vc.hush()
    await vc._on_worker(wire.Cancelled())
    vc.state, vc._session = "listening", "button"
    await vc._on_worker(wire.Transcribe(id="t-fresh", pcm=pcm))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    transcripts = [c for c in sent if isinstance(c, wire.Transcript)]
    assert len(transcripts) == 1
    assert transcripts[0].id == "t-fresh" and transcripts[0].text == "fresh utterance" and not transcripts[0].error

    # On the active generation, a cloud STT error still answers with Transcript(error=...) so
    # CoreTranscription.finish() falls back to the local recognizer.
    cloud.fail = True
    await vc._on_worker(wire.Transcribe(id="t-fallback", pcm=pcm))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    transcripts = [c for c in sent if isinstance(c, wire.Transcript)]
    assert len(transcripts) == 2
    assert transcripts[1].id == "t-fallback" and "offline" in transcripts[1].error

    # Verify CoreTranscription.finish() falls back locally on that error reply.
    class FakeLocal:
        async def accept(self, _chunk):
            return None

        async def finish(self):
            return "local fallback text"

    emitted_worker: list[wire.Event] = []
    link = remote.CoreLink(emitted_worker.append)
    tr = remote.CoreTranscription(link, FakeLocal())
    await tr.accept(np.ones(160, dtype=np.float32) * 0.1)
    finish_task = asyncio.create_task(tr.finish())
    await asyncio.sleep(0)
    assert len(emitted_worker) == 1 and isinstance(emitted_worker[0], wire.Transcribe)
    link.answer(wire.Transcript(id=emitted_worker[0].id, error="offline"))
    assert await finish_task == "local fallback text"


# ── SEC-06: Fail-closed screen lock on startup and owner change ──────────────


class _MemoryTokens:
    async def get(self) -> str:
        return "tok-restore"

    async def put(self, _token: str) -> None:
        pass


def _make_locked_controllers(tmp_path):
    from mei.tools.computer.controller import Desktop
    from mei.protocol import VoiceSettings
    from mei.channels.voice.controller import VoiceController

    h = Harness(tmp_path, script=[{"text": "ok"}])
    emitted: list[tuple[str, dict]] = []
    voice_sent: list[object] = []

    vc = VoiceController(h.engine, lambda kind, payload: emitted.append((kind, payload)),
                         lambda *_: [], tmp_path / "no-models")
    vc._settings = VoiceSettings(enabled=True, stt="local", tts="piper")
    vc._proc = object()  # type: ignore[assignment]
    vc.state = "suspended"

    async def noop():
        pass

    async def fake_send(cmd):
        voice_sent.append(cmd)

    vc._send = fake_send
    vc._follow_mic_users = noop

    async def fake_a11y() -> str:
        return "unix:path=/nonexistent"

    desktop = Desktop("unix:path=/nonexistent", fake_a11y, _MemoryTokens(), tmp_path / "run")
    return vc, desktop, voice_sent


async def test_sec06_controllers_start_conservatively_locked_until_confirmed(tmp_path):
    """SEC-06: Both VoiceController and Desktop start locked by default and refuse capture/observe/act."""
    import pytest
    from mei.tools.computer.controller import DesktopError
    from mei.protocol import ProtocolError

    vc, desktop, _sent = _make_locked_controllers(tmp_path)
    assert vc._locked is True
    assert desktop.locked is True

    with pytest.raises(ProtocolError, match="locked"):
        await vc.listen(None)
    with pytest.raises(ProtocolError, match="locked"):
        await vc.check_mic()
    with pytest.raises(DesktopError, match="locked"):
        await desktop.observe({"id": 1}, [], picture=False)
    with pytest.raises(DesktopError, match="locked"):
        await desktop.act("s1", "press", element="e1")
    with pytest.raises(DesktopError, match="locked"):
        await desktop.allow_screen()


async def test_sec06_startup_owner_change_with_delayed_reply_stays_fail_closed(tmp_path):
    """SEC-06: When NameOwnerChanged fires during startup GetNameOwner and the replacement owner's
    GetActive is delayed, watch_lock settles fail-closed and neither controller can act until unlocked."""
    import pytest
    from dbus_fast import Message, MessageType
    from mei.tools.computer.controller import DesktopError
    from mei.protocol import ProtocolError
    from mei.channels.dbus.screen import SCREENSAVER, fanout_lock, watch_lock

    vc, desktop, _sent = _make_locked_controllers(tmp_path)
    handlers = []
    seen_states: list[bool] = []
    release_new_owner = asyncio.Event()
    new_owner_answer = True  # replacement owner reports locked first

    class FakeBus:
        def add_message_handler(self, fn):
            handlers.append(fn)

        def remove_message_handler(self, fn):
            handlers.remove(fn)

        async def call(self, msg: Message) -> Message:
            if msg.member == "AddMatch":
                return Message(message_type=MessageType.METHOD_RETURN, serial=1, reply_serial=1)
            if msg.member == "GetNameOwner":
                # Simulate ScreenSaver owner changing while initial lookup is in flight.
                handlers[0](Message(
                    message_type=MessageType.SIGNAL, sender="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus", member="NameOwnerChanged", signature="sss",
                    body=[SCREENSAVER, ":1.old", ":1.new"],
                ))
                return Message(message_type=MessageType.METHOD_RETURN, signature="s", body=[":1.old"],
                               serial=2, reply_serial=2)
            if msg.member == "GetActive":
                assert msg.destination == ":1.new"
                await release_new_owner.wait()
                return Message(message_type=MessageType.METHOD_RETURN, signature="b", body=[new_owner_answer],
                               serial=3, reply_serial=3)
            raise AssertionError(msg.member)

    async def on_lock(is_locked: bool) -> None:
        seen_states.append(is_locked)
        await fanout_lock([vc, desktop], is_locked)

    unwatch = await watch_lock(FakeBus(), on_lock)  # type: ignore[arg-type]
    try:
        # While replacement owner's GetActive is still pending, both controllers are fail-closed.
        assert seen_states == [True]
        assert vc._locked is True and desktop.locked is True
        with pytest.raises(ProtocolError, match="locked"):
            await vc.listen(None)
        with pytest.raises(DesktopError, match="locked"):
            await desktop.observe({"id": 1}, [], picture=False)

        # Delayed reply confirms screen IS locked -> stays locked.
        release_new_owner.set()
        await asyncio.sleep(0.02)
        assert vc._locked is True and desktop.locked is True

        # Only when current owner reports unlocked do both controllers open up.
        handlers[0](Message(
            message_type=MessageType.SIGNAL, sender=":1.new", path="/org/gnome/ScreenSaver",
            interface=SCREENSAVER, member="ActiveChanged", signature="b", body=[False],
        ))
        await asyncio.sleep(0.02)
        assert seen_states[-1] is False
        assert vc._locked is False and desktop.locked is False
    finally:
        unwatch()


async def test_sec06_owner_replacement_invalidates_unlocked_and_fans_out_before_cleanup(tmp_path):
    """SEC-06: Replacing an unlocked owner immediately invalidates known-unlocked and fans out
    locked=True to Desktop even while VoiceController is still awaiting worker Suspend cleanup."""
    import pytest
    from dbus_fast import Message, MessageType
    from mei.tools.computer.controller import DesktopError
    from mei.protocol import ProtocolError
    from mei.channels.dbus.screen import SCREENSAVER, fanout_lock, watch_lock
    from mei.channels.voice import wire

    vc, desktop, voice_sent = _make_locked_controllers(tmp_path)
    handlers = []
    owner2_gate = asyncio.Event()
    suspend_started = asyncio.Event()
    suspend_release = asyncio.Event()

    async def slow_voice_send(cmd):
        voice_sent.append(cmd)
        if isinstance(cmd, wire.Suspend):
            suspend_started.set()
            await suspend_release.wait()

    vc._send = slow_voice_send

    class FakeBus:
        def add_message_handler(self, fn):
            handlers.append(fn)

        def remove_message_handler(self, fn):
            handlers.remove(fn)

        async def call(self, msg: Message) -> Message:
            if msg.member == "AddMatch":
                return Message(message_type=MessageType.METHOD_RETURN, serial=1, reply_serial=1)
            if msg.member == "GetNameOwner":
                return Message(message_type=MessageType.METHOD_RETURN, signature="s", body=[":1.owner1"],
                               serial=2, reply_serial=2)
            if msg.member == "GetActive":
                if msg.destination == ":1.owner1":
                    return Message(message_type=MessageType.METHOD_RETURN, signature="b", body=[False],
                                   serial=3, reply_serial=3)
                await owner2_gate.wait()
                return Message(message_type=MessageType.METHOD_RETURN, signature="b", body=[False],
                               serial=4, reply_serial=4)
            raise AssertionError(msg.member)

    unwatch = await watch_lock(
        FakeBus(), lambda is_locked: fanout_lock([vc, desktop], is_locked)  # type: ignore[arg-type]
    )
    try:
        # Initial owner confirmed unlocked.
        assert vc._locked is False and desktop.locked is False

        # Owner changes to :1.owner2 whose GetActive is delayed, while Voice Suspend cleanup blocks.
        handlers[0](Message(
            message_type=MessageType.SIGNAL, sender="org.freedesktop.DBus", path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus", member="NameOwnerChanged", signature="sss",
            body=[SCREENSAVER, ":1.owner1", ":1.owner2"],
        ))
        await asyncio.wait_for(suspend_started.wait(), timeout=2)

        # Even while Voice Suspend cleanup is STILL blocked AND owner2 GetActive hasn't replied,
        # BOTH Voice and Desktop are already locked and refusing actions.
        assert vc._locked is True and desktop.locked is True
        with pytest.raises(ProtocolError, match="locked"):
            await vc.listen(None)
        with pytest.raises(DesktopError, match="locked"):
            await desktop.observe({"id": 1}, [], picture=False)

        # Finish cleanup and let owner2 confirm unlocked -> normal operation resumes.
        suspend_release.set()
        owner2_gate.set()
        await asyncio.sleep(0.02)
        assert vc._locked is False and desktop.locked is False
    finally:
        unwatch()


# ── SEC-09: Separate tool egress permission from cloud model-content disclosure ─


async def test_sec09_offline_shell_grant_on_cloud_does_not_authorize_network_shell(tmp_path):
    """SEC-09: Approving an offline shell.run (whose output goes to a cloud model) for the task
    must NOT authorize a later shell.run(network=True) on the same folder."""
    from mei.agent.context import decide
    from mei.protocol import ResolveApprovalArgs

    h = Harness(tmp_path, preset="cautious", cloud=True, cloud_files="pointed", script=[
        turn(call("shell_run", command="ls", folders=[{"path": "~/Documents", "write": False}], network=False)),
        {"text": "Done."},
    ])
    put(h.env, "~/Documents/info.txt", "offline-only")

    r = h.submit("check Documents")
    assert await h.until(r["task_id"]) == TaskState.WAITING_APPROVAL

    appr = h.approval(r["task_id"])
    assert appr is not None
    card = json.loads(appr["card"])
    assert card["disclosure"]["tool_off_machine"] is False
    assert card["disclosure"]["content"] is True
    assert card["disclosure"]["provider_id"] == "fake"
    assert "task" in card["scopes"]

    # Approve offline command for the whole task.
    h.engine.resolve_approval(
        ResolveApprovalArgs(command_id="sec09-grant-task", approval_id=appr["id"], decision="allow", scope="task"),
        decided_by="shell",
    )
    assert await h.until(r["task_id"]) == TaskState.COMPLETED

    # Verify the created grant keeps tool_off_machine=False and content=True for provider "fake".
    grants = agent.active_grants(h.store, r["task_id"])
    assert len(grants) == 1
    scope = agent.grant_disclosure(h.store, grants[0])
    assert scope.tool_off_machine is False
    assert scope.allows_model_content("fake") is True
    assert scope.allows_model_content("openai") is False

    # Now judge a networked shell.run on the SAME named folder in the SAME task: must still ASK!
    task = repo.task(h.store, r["task_id"])
    seen = decide.Seen(user_texts=["check Documents"], untrusted_content=[], untrusted_other=[],
                       workspace=h.env.workspace(r["conversation_id"]))
    net_action = {"tool": "shell_run", "arguments": json.dumps({
        "command": "curl https://example.com",
        "folders": [{"path": "~/Documents", "write": False}],
        "network": True,
    })}
    net_prop = decide.for_provider(
        decide.prepare(h.engine.loop.d.registry, h.env, net_action, seen),
        cloud=True, cloud_files="pointed", provider_id="fake",
    )
    decision = decide.judge(h.store, h.env, task, net_prop, "balanced")
    assert decision.decision == "ask"
    assert decision.reason == "disclosure"


async def test_sec09_grant_revocation_provider_switch_and_legacy_boolean_fail_closed(tmp_path):
    """SEC-09: Content-disclosure grants respect revocation and provider binding, and legacy
    boolean-only grants fail closed for disclosure while preserving local-operation scopes."""
    from mei.agent.context import decide
    from mei.domain.types import DisclosureScope
    from mei.protocol import RevokeGrantArgs

    h = Harness(tmp_path, cloud=True, cloud_files="pointed", script=[{"text": "ok"}])
    put(h.env, "~/Documents/a.txt", "secret-content")
    r = h.submit("hello")
    assert await h.until(r["task_id"]) == TaskState.COMPLETED

    task = repo.task(h.store, r["task_id"])
    docs = str(h.env.path("~/Documents").resolve())
    doc_file = str(h.env.path("~/Documents/a.txt").resolve())

    # 1. Active content grant for "fake": authorizes "fake", denies "openai", denies after revoke.
    with h.store.tx() as tx:
        g_content = agent.create_grant(
            tx, task_id=r["task_id"], capability="fs.read_text",
            rules=[{"kind": "path", "access": "read", "value": docs, "tree": False}],
            description="Allow reading Documents", approval_id=None,
            disclosure=DisclosureScope(tool_off_machine=False, content=True, cloud=True,
                                       provider_id="fake", provider_label="Fake", cloud_files="pointed"),
        )
    fake_action = {
        "capability": "fs.read_text", "approval_id": None, "grant_id": g_content["id"],
        "resources": json.dumps([{"kind": "path", "value": doc_file, "access": "read", "provenance": "model"}]),
    }
    res_payload = {"data_class": "file_content", "sources": [doc_file]}

    def make_inputs(provider_id: str) -> context.Inputs:
        return context.Inputs(
            h.store, h.env, h.engine.loop.d.registry, Privacy(cloud_files="pointed"),
            ProviderConfig(id=provider_id, model="m", options={"cloud": True}),
            datetime.datetime.now(datetime.UTC),
        )

    assert context._may_send(make_inputs("fake"), fake_action, res_payload) is True
    assert context._may_send(make_inputs("openai"), fake_action, res_payload) is False

    # Revoking the grant immediately blocks content send even for the original provider.
    h.engine.revoke_grant(RevokeGrantArgs(command_id="sec09-revoke", grant_id=g_content["id"]))
    assert context._may_send(make_inputs("fake"), fake_action, res_payload) is False

    # 2. Legacy boolean-only grant (discloses=1, disclosure_scope=NULL, no card proof):
    # fails closed for tool egress AND cloud content, while preserving local-operation reuse!
    with h.store.tx() as tx:
        tx.execute(
            "INSERT INTO grants (id, task_id, capability, resources, description, approval_id, created_at, "
            "discloses, disclosure_scope) VALUES (?, ?, ?, ?, ?, NULL, 1, 1, NULL)",
            ("legacy-g", r["task_id"], "fs.write_text",
             json.dumps([{"kind": "path", "access": "write", "value": docs, "tree": False}]),
             "Legacy write grant"),
        )
        tx.execute(
            "INSERT INTO grants (id, task_id, capability, resources, description, approval_id, created_at, "
            "discloses, disclosure_scope) VALUES (?, ?, ?, ?, ?, NULL, 1, 1, NULL)",
            ("legacy-shell", r["task_id"], "shell.run",
             json.dumps([{"kind": "path", "access": "write", "value": docs, "tree": True}]),
             "Legacy shell grant"),
        )

    legacy_action = {
        "capability": "shell.run", "approval_id": None, "grant_id": "legacy-shell",
        "resources": json.dumps([{"kind": "path", "value": doc_file, "access": "read", "provenance": "model"}]),
    }
    assert context._may_send(make_inputs("fake"), legacy_action, res_payload) is False

    seen = decide.Seen(user_texts=["hello"], untrusted_content=[], untrusted_other=[],
                       workspace=h.env.workspace(r["conversation_id"]))
    # Legacy shell grant fails closed on networked shell.run.
    net_prop = decide.prepare(
        h.engine.loop.d.registry, h.env,
        {"tool": "shell_run", "arguments": json.dumps({
            "command": "curl https://example.com",
            "folders": [{"path": "~/Documents", "write": False}],
            "network": True,
        })},
        seen,
    )
    assert decide.judge(h.store, h.env, task, net_prop, "cautious").decision == "ask"

    # Legacy write grant still covers local fs.write_text on the granted folder.
    write_prop = decide.prepare(
        h.engine.loop.d.registry, h.env,
        {"tool": "fs_write_text", "arguments": json.dumps({"path": "~/Documents/b.txt", "text": "hi"})},
        seen,
    )
    write_dec = decide.judge(h.store, h.env, task, write_prop, "cautious")
    assert write_dec.decision == "allow" and write_dec.grant_id == "legacy-g"


# ── SEC-10: Bind chat credential attachment to configured endpoint origin ────


async def test_sec10_resumed_task_never_sends_rotated_key_to_replaced_endpoint(tmp_path):
    """SEC-10: Changing a provider's endpoint URL and rotating its key must prevent a resumed task
    created against the old endpoint from ever sending the rotated key to the replaced gateway."""
    from mei import app
    from mei.protocol import Config, ProviderSettings, TaskCommandArgs
    from mei.models.transport.catalog import chat_credential_allowed

    # Direct unit assertions on chat_credential_allowed.
    assert chat_credential_allowed("openai", "https://api.openai.com/v1/chat/completions", "")
    assert not chat_credential_allowed("openai", "https://api.openai.com/v1/chat/completions",
                                       "https://gateway-b.example/v1/chat/completions")
    assert chat_credential_allowed("custom", "https://gateway-b.example/v1/chat/completions",
                                   "https://gateway-b.example/v1/chat/completions")
    assert not chat_credential_allowed("custom", "https://gateway-a.example/v1/chat/completions",
                                       "https://gateway-b.example/v1/chat/completions")

    # End-to-end resumed task test with in-memory HTTP transport.
    sent_requests: list[tuple[str, str]] = []
    current_key = {"value": "sk-gateway-a-original-1111"}
    sse_ok = (
        f'data: {json.dumps({"choices": [{"delta": {"content": "hello"}}]})}\n\n'
        f'data: {json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})}\n\n'
        "data: [DONE]\n\n"
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        sent_requests.append((str(request.url), request.headers.get("authorization", "")))
        return httpx.Response(200, content=sse_ok, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        async def key_for(_pid: str) -> str:
            return current_key["value"]

        h = Harness(tmp_path, cloud=True)
        h.engine.loop.d.make_provider = app.provider_factory(client, key_for, store=h.store)

        # Configure custom provider on gateway A and create a task that becomes INTERRUPTED before sending.
        rev, cfg = repo.get_config(h.store)
        h.engine.update_config(UpdateConfigArgs(
            revision=rev,
            config=Config(
                active="custom",
                providers={"custom": ProviderSettings(model="m1", url="https://gateway-a.example/v1/chat/completions")},
                privacy=cfg.privacy, approvals=cfg.approvals, clients=cfg.clients, memory=cfg.memory,
            ),
        ))
        with h.store.tx() as tx:
            conv = repo.create_conversation(tx, "sec10")
            msg = repo.add_message(tx, conv["id"], "user", "resume me")
            task = repo.create_task(tx, conv["id"], msg["id"], {
                "id": "custom", "model": "m1", "url": "https://gateway-a.example/v1/chat/completions",
            })
            repo.set_task_state(tx, task["id"], TaskState.RUNNING)
            repo.set_task_state(tx, task["id"], TaskState.INTERRUPTED, error="restarted")

        # User replaces endpoint with gateway B and rotates the API key.
        rev, cfg = repo.get_config(h.store)
        h.engine.update_config(UpdateConfigArgs(
            revision=rev,
            config=Config(
                active="custom",
                providers={"custom": ProviderSettings(model="m1", url="https://gateway-b.example/v1/chat/completions")},
                privacy=cfg.privacy, approvals=cfg.approvals, clients=cfg.clients, memory=cfg.memory,
            ),
        ))
        current_key["value"] = "sk-gateway-b-rotated-9999"

        # Resuming the stale task must fail closed without contacting gateway A.
        h.engine.resume(TaskCommandArgs(command_id="sec10-resume", task_id=task["id"]))
        assert await h.until(task["id"]) == TaskState.FAILED
        assert sent_requests == []
        failed_task = repo.task(h.store, task["id"])
        assert "endpoint" in (failed_task["error"] or "").lower()
        assert "sk-gateway-b-rotated-9999" not in (failed_task["error"] or "")

        # A brand-new task targeting the newly configured gateway B succeeds with the rotated key.
        new_r = h.submit("fresh request", conversation_id=conv["id"])
        assert await h.until(new_r["task_id"]) == TaskState.COMPLETED
        assert len(sent_requests) == 1
        assert sent_requests[0][0].startswith("https://gateway-b.example/")
        assert "sk-gateway-b-rotated-9999" in sent_requests[0][1]


# ── SEC-02 (remaining gap): Adapter compatibility retries rebuild context ────


async def test_sec02_openai_stream_options_compatibility_retry_rebuilds_context(tmp_path):
    """SEC-02: When OpenAIChatProvider falls back after a `stream_options` 400, Streamer rebuilds
    context so a memory marked local_only during the first attempt never enters the retry body."""
    from mei.models.providers.openai_chat import OpenAIChatProvider

    h = Harness(tmp_path, cloud=True)
    with h.store.tx() as tx:
        saved = mem.add_memory(tx, "My private vault code is SEC02-OPENAI-COMPAT",
                               provenance="user_stated", status="active", task_id=None, conversation_id=None)

    bodies: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        bodies.append(body)
        if "stream_options" in body:
            h.engine.update_memory(
                UpdateMemoryArgs(command_id="sec02-oai-local", memory_id=saved["id"],
                                 patch=MemoryPatch(sensitivity="local_only")),
                from_shell=True,
            )
            return httpx.Response(400, json={"error": {"message": "unknown field stream_options"}})
        sse = (
            f'data: {json.dumps({"choices": [{"delta": {"content": "ok"}}]})}\n\n'
            f'data: {json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})}\n\n'
            "data: [DONE]\n\n"
        ).encode()
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        provider = OpenAIChatProvider(client, label="OpenAI", url="https://api.openai.com/v1/chat/completions",
                                      model="gpt-4o", include_usage=True)

        async def make_provider(_cfg: ProviderConfig):
            return provider

        h.engine.loop.d.make_provider = make_provider
        r = h.submit("what is my private vault code?")
        assert await h.until(r["task_id"]) == TaskState.COMPLETED

    assert len(bodies) == 2
    assert "stream_options" in bodies[0]
    assert "SEC02-OPENAI-COMPAT" in json.dumps(bodies[0])
    assert "stream_options" not in bodies[1]
    assert "SEC02-OPENAI-COMPAT" not in json.dumps(bodies[1])


async def test_sec02_ollama_think_compatibility_retry_rebuilds_context(tmp_path):
    """SEC-02: When OllamaProvider falls back after a `think` 400 on a cloud-hosted model, Streamer
    rebuilds context so a memory marked local_only during the first attempt is omitted on retry."""
    from mei.protocol import Config, ProviderSettings
    from mei.models.providers.ollama import OllamaProvider

    h = Harness(tmp_path, cloud=True)
    rev, cfg = repo.get_config(h.store)
    h.engine.update_config(UpdateConfigArgs(
        revision=rev,
        config=Config(
            active="ollama",
            providers={"ollama": ProviderSettings(model="gemma4:cloud", url="http://127.0.0.1:11434/api/chat")},
            privacy=cfg.privacy, approvals=cfg.approvals, clients=cfg.clients, memory=cfg.memory,
        ),
    ))
    with h.store.tx() as tx:
        saved = mem.add_memory(tx, "My private vault code is SEC02-OLLAMA-COMPAT",
                               provenance="user_stated", status="active", task_id=None, conversation_id=None)

    bodies: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        bodies.append(body)
        if "think" in body:
            h.engine.update_memory(
                UpdateMemoryArgs(command_id="sec02-oll-local", memory_id=saved["id"],
                                 patch=MemoryPatch(sensitivity="local_only")),
                from_shell=True,
            )
            return httpx.Response(400, json={"error": "model does not support thinking"})
        ndjson = (json.dumps({"message": {"role": "assistant", "content": "ok"}, "done": True}) + "\n").encode()
        return httpx.Response(200, content=ndjson)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        provider = OllamaProvider(client, label="Ollama", url="http://127.0.0.1:11434/api/chat", model="gemma4:cloud")

        async def make_provider(_cfg: ProviderConfig):
            return provider

        h.engine.loop.d.make_provider = make_provider
        r = h.submit("what is my private vault code?")
        assert await h.until(r["task_id"]) == TaskState.COMPLETED

    assert len(bodies) == 2
    assert "think" in bodies[0]
    assert "SEC02-OLLAMA-COMPAT" in json.dumps(bodies[0])
    assert "think" not in bodies[1]
    assert "SEC02-OLLAMA-COMPAT" not in json.dumps(bodies[1])


# ── SEC-04 (remaining gaps) + REL-05 + REL-06 ────────────────────────────────


async def test_rel05_prefix_aware_scrubber_flushes_ordinary_text_and_discards_cancel_prefix():
    """REL-05: Ordinary text flushes immediately with zero holdback before Done; cancelling while a
    stream pauses mid-secret-prefix preserves earlier safe text and discards the ambiguous prefix."""
    from mei.models.factory import KeyScrubbingProvider

    secret = "sk-rel05-very-secret-token-4422"
    paused = asyncio.Event()
    resume = asyncio.Event()

    class PausedProvider:
        label = "PausedCloud"
        model = "gpt-test"

        async def stream(self, _req: ModelRequest):
            yield TextDelta("Hello world, here is your answer.")
            paused.set()
            await resume.wait()
            yield TextDelta(" And prefix " + secret[:10])
            await asyncio.Future()  # stays open until caller cancels

    wrapped = KeyScrubbingProvider(PausedProvider(), secret)
    gen = wrapped.stream(ModelRequest([]))
    try:
        # First ordinary phrase arrives immediately on the first delta (before upstream even advances past yield).
        first = await asyncio.wait_for(gen.__anext__(), timeout=2)
        assert first == TextDelta("Hello world, here is your answer.")
        assert not paused.is_set()

        # Resume -> upstream emits safe prefix + ambiguous secret prefix, then stalls.
        resume.set()
        second = await asyncio.wait_for(gen.__anext__(), timeout=2)
        assert paused.is_set()
        assert second == TextDelta(" And prefix ")

        # Cancel mid-prefix -> ambiguous trailing secret prefix is discarded, never yielded.
        await gen.aclose()
    finally:
        await gen.aclose()


async def test_sec04_legacy_short_key_catalog_and_cloud_stt_scrubbing(tmp_path):
    """SEC-04: Legacy short keys are scrubbed boundary-aware in chat, credential-bearing model IDs
    are dropped from ListModels, and reflected credentials are scrubbed from cloud STT transcripts."""
    import numpy as np
    from mei.models.transport import catalog as models
    from mei.models.factory import KeyScrubbingProvider
    from mei.channels.voice.cloud import CloudSpeech

    # 1. Legacy short key (< 8 chars) scrubbed boundary-aware across chunks without mangling words.
    short_key = "mykey"
    inner = _ScriptedStreamProvider([
        TextDelta("Use mykeyboard and secret my"),
        TextDelta("key! Also end my"),
        TextDelta("key"),
        Done(),
    ])
    wrapped = KeyScrubbingProvider(inner, short_key)
    out = "".join([ev.text async for ev in wrapped.stream(ModelRequest([])) if isinstance(ev, TextDelta)])
    assert out == "Use mykeyboard and secret [redacted]! Also end [redacted]"

    # 2. Model catalog drops model IDs containing exact long key, legacy short key, or secret patterns.
    long_key = "sk-sec04-catalog-key-991122"
    catalog_body = {
        "data": [
            {"id": "gpt-4o"},
            {"id": f"leak-{long_key}"},
            {"id": "leak-AIzaSyD1234567890abcdefghij"},
            {"id": "claude-sonnet-4-6"},
        ]
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=catalog_body)),
        trust_env=False,
    ) as client:
        res = await models.list_models(client, "openai", api_key=long_key)
    assert res.models == ["gpt-4o", "claude-sonnet-4-6"]

    short_catalog = {"data": [{"id": "safe-model"}, {"id": f"bad/{short_key}/v1"}]}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=short_catalog)),
        trust_env=False,
    ) as client:
        res_short = await models.list_models(client, "custom", url="https://gw.example/v1/chat/completions",
                                             api_key=short_key)
    assert res_short.models == ["safe-model"]

    # 3. Cloud STT scrubs reflected exact credentials (long and short) and secret patterns.
    stt_key = "gsk-sec04-voice-secret-8833"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"text": f"hello {stt_key} and Bearer supersecrettoken12345"})
        ),
        trust_env=False,
    ) as client:
        async def key_for(_pid: str) -> str:
            return stt_key

        speech = CloudSpeech(client, key_for)
        transcript = await speech.transcribe("groq", np.zeros(1600, dtype=np.float32))
    assert stt_key not in transcript
    assert "supersecrettoken12345" not in transcript
    assert "[redacted]" in transcript


async def test_rel06_direct_loopback_client_preserves_ssl_cert_env_while_bypassing_proxies(tmp_path, monkeypatch):
    """REL-06: make_clients() keeps SSL_CERT_FILE / SSL_CERT_DIR trusted on local_client while
    still bypassing HTTP_PROXY / HTTPS_PROXY."""
    import subprocess
    from mei.models.transport import http as http_stream

    cert_file = tmp_path / "custom-ca.pem"
    key_file = tmp_path / "custom-ca.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_file), "-out", str(cert_file),
            "-days", "1", "-subj", "/CN=Mei-Test-Loopback-CA",
        ],
        check=True, capture_output=True,
    )

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8443")
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))

    cloud_client, local_client = http_stream.make_clients(user_agent="mei-test/1")
    async with cloud_client, local_client:
        # Local client has zero proxy mounts (SEC-03).
        assert local_client._mounts == {}
        assert cloud_client._mounts != {}

        # Local client's SSLContext loaded our temporary custom CA (REL-06).
        ssl_ctx = local_client._transport._pool._ssl_context  # type: ignore[union-attr,attr-defined]
        subjects = [str(c.get("subject", "")) for c in ssl_ctx.get_ca_certs()]
        assert any("Mei-Test-Loopback-CA" in s for s in subjects)


# ── SEC-05 & SEC-06 (remaining gaps): Synchronous stop fence & non-blocking lock gate ─


async def test_sec05_hush_and_stop_fence_late_transcribe_and_dictation_during_monitor_cleanup(tmp_path):
    """SEC-05: While hush() or stop() awaits mic-user monitor cleanup before CancelListen/Quit,
    late wire.Transcribe and dictation wire.Final events must never invoke cloud STT or Live submit."""
    import numpy as np
    from mei.channels.voice import wire
    from mei.channels.voice.worker import remote

    cloud_calls: list[int] = []

    class RecordingCloud:
        async def transcribe(self, _backend, audio):
            cloud_calls.append(len(audio))
            return "must not happen"

    h, vc, emitted, sent = _make_voice_controller(tmp_path, RecordingCloud())
    pcm = remote.pcm(np.zeros(1600, dtype=np.float32))

    # 1. Gated monitor cleanup during hush() on a dictation-only session.
    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()

    async def gated_follow():
        cleanup_entered.set()
        await cleanup_release.wait()

    vc._follow_mic_users = gated_follow
    vc.state, vc._session, vc._dictating = "listening", "dictate", True

    hush_task = asyncio.create_task(vc.hush())
    await asyncio.wait_for(cleanup_entered.wait(), timeout=2)

    # While hush() is blocked in monitor cleanup, feed late Transcribe + late dictation Final.
    await vc._on_worker(wire.Transcribe(id="late-hush-t", pcm=pcm))
    await vc._on_worker(wire.Final(text="dictation only never send to live"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert cloud_calls == []
    assert repo.list_conversations(h.store) == []
    assert not [p for kind, p in emitted if kind == "voice.partial"]

    cleanup_release.set()
    await asyncio.wait_for(hush_task, timeout=2)
    await vc._on_worker(wire.Cancelled())

    # 2. Normal "Done dictating" still keeps final words in the composer (dictation=True, no Live task).
    async def fast_follow():
        pass

    vc._follow_mic_users = fast_follow
    vc.state, vc._session, vc._dictating = "listening", "dictate", True
    await vc.listen(None)  # Done dictating -> clears _session, keeps _dictating=True, sends DoneTalking
    assert any(isinstance(c, wire.DoneTalking) for c in sent)
    await vc._on_worker(wire.Final(text="keep in composer"))
    partials = [p for kind, p in emitted if kind == "voice.partial" and p["final"]]
    assert len(partials) == 1 and partials[0]["dictation"] is True
    assert repo.list_conversations(h.store) == []

    # 3. Gated monitor cleanup during stop() also blocks late Transcribe and late dictation Final.
    stop_entered = asyncio.Event()
    stop_release = asyncio.Event()

    async def gated_mic_stop():
        stop_entered.set()
        await stop_release.wait()

    vc._mic_users.stop = gated_mic_stop  # type: ignore[method-assign]
    vc.state, vc._session, vc._dictating = "listening", "dictate", True
    vc._proc = object()  # type: ignore[assignment]
    # Use a dummy proc with stdin=None and wait() returning immediately so stop() finishes cleanly.
    class _DummyProc:
        stdin = None
        async def wait(self):
            return 0
        def kill(self):
            pass
    vc._proc = _DummyProc()  # type: ignore[assignment]

    stop_task = asyncio.create_task(vc.stop())
    await asyncio.wait_for(stop_entered.wait(), timeout=2)

    await vc._on_worker(wire.Transcribe(id="late-stop-t", pcm=pcm))
    await vc._on_worker(wire.Final(text="late final during stop"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert cloud_calls == []
    assert repo.list_conversations(h.store) == []

    stop_release.set()
    await asyncio.wait_for(stop_task, timeout=2)


async def test_sec06_new_lock_signal_takes_effect_immediately_during_stalled_voice_resume(tmp_path):
    """SEC-06: When voice Resume I/O stalls on unlock, a newer valid screen-lock signal must apply
    locked=True to both VoiceController and Desktop immediately, and stale Resume completion must
    never reopen capture."""
    import pytest
    from dbus_fast import Message, MessageType
    from mei.tools.computer.controller import DesktopError
    from mei.protocol import ProtocolError
    from mei.channels.dbus.screen import SCREENSAVER, fanout_lock, watch_lock
    from mei.channels.voice import wire

    vc, desktop, voice_sent = _make_locked_controllers(tmp_path)
    vc._session = "button"  # an active Live session that would otherwise call _go_on() after Resume
    handlers = []
    resume_started = asyncio.Event()
    resume_release = asyncio.Event()

    async def slow_resume_send(cmd):
        voice_sent.append(cmd)
        if isinstance(cmd, wire.Resume):
            resume_started.set()
            await resume_release.wait()

    vc._send = slow_resume_send

    class FakeBus:
        def add_message_handler(self, fn):
            handlers.append(fn)

        def remove_message_handler(self, fn):
            handlers.remove(fn)

        async def call(self, msg: Message) -> Message:
            if msg.member == "AddMatch":
                return Message(message_type=MessageType.METHOD_RETURN, serial=1, reply_serial=1)
            if msg.member == "GetNameOwner":
                return Message(message_type=MessageType.METHOD_RETURN, signature="s", body=[":1.shell"],
                               serial=2, reply_serial=2)
            if msg.member == "GetActive":
                return Message(message_type=MessageType.METHOD_RETURN, signature="b", body=[True],
                               serial=3, reply_serial=3)
            raise AssertionError(msg.member)

    unwatch = await watch_lock(
        FakeBus(), lambda is_locked: fanout_lock([vc, desktop], is_locked)  # type: ignore[arg-type]
    )
    try:
        assert vc._locked is True and desktop.locked is True

        # Unlock arrives -> Resume begins draining and stalls.
        handlers[0](Message(
            message_type=MessageType.SIGNAL, sender=":1.shell", path="/org/gnome/ScreenSaver",
            interface=SCREENSAVER, member="ActiveChanged", signature="b", body=[False],
        ))
        await asyncio.wait_for(resume_started.wait(), timeout=2)
        assert vc._locked is False and desktop.locked is False

        # Newer valid screen-lock signal arrives WHILE Resume is still stalled!
        handlers[0](Message(
            message_type=MessageType.SIGNAL, sender=":1.shell", path="/org/gnome/ScreenSaver",
            interface=SCREENSAVER, member="ActiveChanged", signature="b", body=[True],
        ))
        await asyncio.sleep(0)

        # BOTH controllers immediately report locked and refuse capture/observe BEFORE Resume finishes!
        assert vc._locked is True and desktop.locked is True
        with pytest.raises(ProtocolError, match="locked"):
            await vc.listen(None)
        with pytest.raises(DesktopError, match="locked"):
            await desktop.observe({"id": 1}, [], picture=False)

        # Now release the stalled Resume -> stale unlock MUST NOT reopen capture or send Listen,
        # and the queued Suspend is sent right after Resume drains.
        resume_release.set()
        await asyncio.sleep(0.02)
        assert vc._locked is True and desktop.locked is True
        assert vc.state == "suspended"
        assert not any(isinstance(c, wire.Listen) for c in voice_sent)
        assert any(isinstance(c, wire.Suspend) for c in voice_sent)
    finally:
        unwatch()










