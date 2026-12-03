"""Wave 2B regression tests: computer-use lock/spawn safety, voice privacy/lifecycle/bounds,
and provider JSON-shape + Unicode/chunk-invariant `<think>` parsing
(DESK-101, DESK-102, VOI-102..106, PROV-101, CR-H05, CR-H06)."""

import asyncio
import json
from dataclasses import dataclass

import httpx
import numpy as np
import pytest

from agent_harness import Harness
from mei.channels.voice import cloud as voice_cloud
from mei.channels.voice.models import download as voice_download
from mei.channels.voice import wire as voice_wire
from mei.channels.voice.worker import pipeline, remote
from mei.channels.voice.controller import VoiceController
from mei.channels.voice.audio.types import SAMPLE_RATE, Speech, VoiceError
from mei.models.base import ChatTurn, ModelRequest, ProviderError
from mei.models.providers.anthropic import AnthropicProvider
from mei.models.providers.gemini import GeminiProvider
from mei.models.providers.ollama import OllamaProvider
from mei.models.providers.openai_chat import OpenAIChatProvider
from mei.models.providers.openai_normalize import StreamNormalizer
from mei.protocol import ProtocolError
from mei.tools.computer import controller as desktop_ctl
from mei.tools.computer import wire as desktop_wire
from mei.tools.computer.controller import Desktop, DesktopError


# ── DESK-101 / DESK-102 / CR-H05 ─────────────────────────────────────────────


def test_cr_h05_computer_wire_rejects_non_string_op_as_wire_error():
    """Unhashable or non-string `op` fields must raise `WireError`, never `TypeError`."""
    for bad in (b'{"op": []}', b'{"op": {"nested": 1}}', b'{"op": 123}', b'{"op": null}'):
        with pytest.raises(desktop_wire.WireError):
            desktop_wire.command(bad)
        with pytest.raises(desktop_wire.WireError):
            desktop_wire.event(bad)


async def test_desk101_ensure_session_fences_screen_lock_and_closes_session(tmp_path):
    """If the screen locks while `OpenSession` is in flight, `ensure_session` closes the session
    and raises `DesktopError('unavailable', ...)` instead of leaving `_session_open = True`."""
    class FakeTokens:
        async def get(self) -> str:
            return "tok-1"

        async def put(self, token: str) -> None:
            pass

    d = Desktop("unix:path=/tmp/fake", lambda: asyncio.sleep(0, result=""), FakeTokens(), tmp_path,
                initially_locked=False)
    sent: list[object] = []

    async def fake_request(cmd):
        sent.append(cmd)
        if isinstance(cmd, desktop_wire.OpenSession):
            # Simulate screen locking while portal OpenSession is in flight.
            d.apply_lock(True)
            return {"restore_token": "tok-2"}
        return {}

    d._request = fake_request  # type: ignore[method-assign]
    with pytest.raises(DesktopError) as exc:
        await d.ensure_session()
    assert exc.value.error == "unavailable"
    assert d._session_open is False
    assert any(isinstance(c, desktop_wire.CloseSession) for c in sent)


async def test_desk102_spawn_cancellation_cleans_up_proxy_and_socket(tmp_path, monkeypatch):
    """Cancelling `Desktop._spawn()` while waiting for proxy readiness kills the proxy,
    closes pipe FDs, and unlinks the socket."""
    killed = False
    waited = False

    class FakeProxy:
        returncode = None

        def kill(self) -> None:
            nonlocal killed
            killed = True
            self.returncode = -9

        async def wait(self) -> int:
            nonlocal waited
            waited = True
            return -9

    async def fake_exec(*_args, **_kwargs):
        return FakeProxy()

    async def cancelled_read_byte(_fd: int) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(desktop_ctl.jail, "missing", lambda: "")
    monkeypatch.setattr(desktop_ctl.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(desktop_ctl, "_read_byte", cancelled_read_byte)

    class EmptyTokens:
        async def get(self) -> str:
            return ""

        async def put(self, token: str) -> None:
            pass

    d = Desktop("unix:path=/tmp/fake", lambda: asyncio.sleep(0, result=""), EmptyTokens(), tmp_path,
                initially_locked=False)
    with pytest.raises(asyncio.CancelledError):
        await d._spawn()
    assert killed and waited
    assert list(tmp_path.glob("desktop-*.bus")) == []


# ── VOI-103: VAD gating prevents cloud STT on pure silence ───────────────────


async def test_voi103_listener_never_calls_stt_finish_on_pure_silence():
    """When no speech is detected before `max_s`, `Listener.listen` yields `NoSpeech` and
    never calls `stt.finish()`."""
    finished = 0
    accepted = 0

    class SilentSource:
        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def chunks(self, samples: int = 1600):
            for _ in range(15):
                yield np.zeros(samples, np.float32)

    class NeverSpeechVad:
        def reset(self) -> None:
            pass

        def is_speech(self, _chunk) -> bool:
            return False

        def quiet_for(self) -> float:
            return 1.0

    class TrackingStt:
        name = "tracking"

        def open(self):
            return self

        async def accept(self, _chunk):
            nonlocal accepted
            accepted += 1
            return None

        async def finish(self) -> str:
            nonlocal finished
            finished += 1
            return "hallucinated"

    listener = pipeline.Listener(
        SilentSource(),  # type: ignore[arg-type]
        NeverSpeechVad(),  # type: ignore[arg-type]
        TrackingStt(),  # type: ignore[arg-type]
        pipeline.Endpointing(no_speech_s=0.0, max_s=0.5),
    )
    heard = [ev async for ev in listener.listen()]
    assert heard == [pipeline.NoSpeech()]
    assert accepted == 0
    assert finished == 0


# ── VOI-104: Privacy-first local TTS routing ─────────────────────────────────


async def test_voi104_core_tts_synthesize_local_never_uses_cloud():
    """`CoreTts.synthesize_local` routes directly to the local fallback without touching `CoreLink`."""
    emitted: list[object] = []
    link = remote.CoreLink(emitted.append)

    class FakeLocalTts:
        name = "piper"

        def warm(self) -> None:
            pass

        async def synthesize(self, text: str) -> Speech:
            return Speech(np.ones(100, np.float32), SAMPLE_RATE)

    tts = remote.CoreTts(link, FakeLocalTts())  # type: ignore[arg-type]
    speech = await tts.synthesize_local("private answer")
    assert len(speech.samples) == 100
    assert emitted == []


async def test_voi104_controller_marks_local_model_and_sensitive_read_replies_local_only(tmp_path):
    """Replies from local models or tasks with sensitive reads are flagged `local_only=True`."""
    local_h = Harness(tmp_path / "local", cloud=False, script=[{"text": "local answer"}])
    res_local = local_h.submit("hi")
    await local_h.until(res_local["task_id"])
    vc_local = VoiceController(local_h.engine, lambda _t, _p: None, lambda *_a: [],
                               models=tmp_path / "m1", initially_locked=False)
    assert vc_local._reply_local_only(task_id=res_local["task_id"]) is True

    cloud_h = Harness(tmp_path / "cloud", cloud=True, script=[{"text": "cloud answer"}])
    res_cloud = cloud_h.submit("hi")
    await cloud_h.until(res_cloud["task_id"])
    vc_cloud = VoiceController(cloud_h.engine, lambda _t, _p: None, lambda *_a: [],
                               models=tmp_path / "m2", initially_locked=False)
    assert vc_cloud._reply_local_only(task_id=res_cloud["task_id"]) is False

    # Mark a sensitive read action on the cloud task -> now local_only must be True.
    msg = cloud_h.store.read_must("SELECT id FROM messages WHERE task_id = ? LIMIT 1", (res_cloud["task_id"],))
    with cloud_h.store.tx() as tx:
        tx.execute(
            "INSERT INTO batches (id, task_id, message_id, seen_ordinal, size, created_at) "
            "VALUES ('b-sens', ?, ?, 1, 1, 1)",
            (res_cloud["task_id"], msg["id"]),
        )
        tx.execute(
            "INSERT INTO actions (id, task_id, batch_id, position, call_id, tool, capability, arguments, "
            "execution, disposition, result, created_at) "
            "VALUES ('a-sens', ?, 'b-sens', 0, 'c1', 'fs_read_text', 'fs.read_text', '{}', "
            "'succeeded', 'confirmed', ?, 1)",
            (res_cloud["task_id"], json.dumps({"ok": True, "sensitive": True})),
        )
    assert vc_cloud._reply_local_only(task_id=res_cloud["task_id"]) is True


# ── VOI-102 / VOI-105 / VOI-106 / CR-H06 ────────────────────────────────────


async def test_voi102_voi105_voi106_controller_detach_lock_and_reload_failure(tmp_path):
    """Client detach cancels owned button/dictate capture; lock blocks read_aloud/test_speaker;
    unloaded reload failure transitions explicitly to `unavailable`."""
    h = Harness(tmp_path, script=[{"text": "ok"}])
    vc = VoiceController(h.engine, lambda _t, _p: None, lambda *_a: [],
                         models=tmp_path / "models", initially_locked=True)

    # VOI-105: locked screen blocks read_aloud and test_speaker.
    with pytest.raises(ProtocolError):
        await vc.read_aloud("m1", "hello")
    with pytest.raises(ProtocolError):
        await vc.test_speaker()

    # VOI-106: unloaded reload failure transitions to unavailable.
    vc._locked = False
    vc._ready.set()
    vc.state = "idle"
    await vc._on_failed(voice_wire.Failed(part="speech", message="missing model", ended=True, unloaded=True))
    assert vc.state == "unavailable"
    assert "missing model" in vc.note

    # VOI-102: detaching the owning client hushes button/dictate capture.
    vc.state = "listening"
    vc._session = "button"
    vc._session_owner = ":1.42"
    hushed = False

    async def fake_hush() -> None:
        nonlocal hushed
        hushed = True
        vc._session = None
        vc._session_owner = None

    vc.hush = fake_hush  # type: ignore[method-assign]
    await vc.on_client_detached(":1.99")  # different sender: ignored
    assert not hushed
    await vc.on_client_detached(":1.42")  # owner: hushed
    assert hushed


async def test_cr_h06_cloud_speech_bounds_and_download_missing_location(tmp_path, monkeypatch):
    """CloudSpeech enforces response byte cap and validates base64; download_checked rejects
    redirects missing `Location`; remote.samples validates base64."""
    monkeypatch.setattr(voice_cloud, "MAX_CLOUD_RESPONSE_BYTES", 32)

    async def key_for(_p: str) -> str:
        return "sk-test-key"

    def huge_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 64)

    async with httpx.AsyncClient(transport=httpx.MockTransport(huge_handler)) as client:
        cs = voice_cloud.CloudSpeech(client, key_for)
        with pytest.raises(VoiceError, match="more audio than allowed"):
            await cs.synthesize("openai", "hello")

    def bad_b64_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"inlineData": {"data": "!!!not-base64!!!", "mimeType": "audio/L16"}}]}}]
        })

    monkeypatch.setattr(voice_cloud, "MAX_CLOUD_RESPONSE_BYTES", 1024 * 1024)
    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_b64_handler)) as client:
        cs = voice_cloud.CloudSpeech(client, key_for)
        with pytest.raises(VoiceError, match="without audio"):
            await cs.synthesize("gemini", "hello")

    with pytest.raises(VoiceError, match="invalid audio"):
        remote.samples("!!!not-base64!!!")

    @dataclass
    class _Pin:
        part: str = "model"
        url: str = "https://example.test/m.tar.bz2"
        sha256: str = "0" * 64
        size: int = 10

    def bad_redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302)  # missing Location header

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_redirect)) as client:
        with pytest.raises(VoiceError, match="without a destination"):
            await voice_download.download_checked(client, _Pin(), tmp_path / "m.part", None)


# ── PROV-101: Provider frame validation & Unicode/chunk-invariant think tags ─


async def test_prov101_providers_map_wrong_shaped_frames_to_provider_error():
    """Malformed JSON frame shapes must raise `ProviderError`, never `AttributeError`/`TypeError`."""
    req = ModelRequest(messages=[ChatTurn(role="user", content="hi")])

    def _sse(obj: object) -> httpx.AsyncClient:
        payload = f"data: {json.dumps(obj)}\n\n".encode()
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=payload)))

    def _ndjson(obj: object) -> httpx.AsyncClient:
        payload = (json.dumps(obj) + "\n").encode()
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=payload)))

    async with _sse({"candidates": "not-a-list"}) as client:
        p = GeminiProvider(client, label="Gemini", base_url="https://example.test", model="gemini-2.5",
                           headers={"x-goog-api-key": "k"})
        with pytest.raises(ProviderError):
            _ = [e async for e in p.stream(req)]

    async with _sse({"type": "content_block_delta", "index": 0, "delta": "not-a-dict"}) as client:
        p = AnthropicProvider(client, label="Anthropic", url="https://example.test", model="claude",
                              headers={"x-api-key": "k"})
        with pytest.raises(ProviderError):
            _ = [e async for e in p.stream(req)]

    async with _ndjson({"message": ["not-a-dict"]}) as client:
        p = OllamaProvider(client, label="Ollama", url="https://example.test/api/chat", model="llama3")
        with pytest.raises(ProviderError):
            _ = [e async for e in p.stream(req)]

    async with _sse({"choices": "not-a-list"}) as client:
        p = OpenAIChatProvider(client, label="OpenAI", url="https://example.test/v1/chat/completions", model="gpt-4o")
        with pytest.raises(ProviderError):
            _ = [e async for e in p.stream(req)]


def test_prov101_stream_normalizer_chunk_invariant_and_unicode_safe():
    """Mid-line `<reasoning>...</reasoning>` is invariant to chunk splits, and length-changing
    Unicode uppercase (`İ`) before `<think>` never shifts tag indices."""
    def collect(parts: list[str]) -> tuple[str, str]:
        n = StreamNormalizer()
        out = [n.consume({"choices": [{"delta": {"content": p}}]}) for p in parts] + [n.flush()]
        return "".join(t for t, _ in out), "".join(r for _, r in out)

    whole = "Before <reasoning>private note</reasoning> after"
    assert collect([whole]) == ("Before  after", "private note")
    assert collect(["Before <reasoning>pri", "vate note</reasoning> after"]) == ("Before  after", "private note")
    assert collect(list(whole)) == ("Before  after", "private note")

    # Turkish dotted capital İ (\u0130) expands from 1 char to 2 chars under str.lower() ('i\u0307').
    unicode_sample = "İstanbul İİİ\n<THINK>secret</THINK>Merhaba"
    assert collect([unicode_sample]) == ("İstanbul İİİ\nMerhaba", "secret")
    assert collect(["İstanbul İİİ\n<THI", "NK>sec", "ret</TH", "INK>Merhaba"]) == ("İstanbul İİİ\nMerhaba", "secret")
