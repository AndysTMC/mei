"""Deterministic VoiceController FSM tests driven by a lightweight fake stdio worker.

Runs in <1 s with zero ONNX models or live audio so every CI run exercises VoiceController's
state machine, task cancellation, dictation, lock suspension, and mic-check error propagation.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from agent_harness import Harness
from mei.agent.events import EventBus
from mei.protocol import ProtocolError, VoiceSettings
from mei.memory.store import repo
from mei.channels.voice.controller import VoiceController
from mei.channels.voice.models.registry import KROKO, PIPER, SILERO

QUIET_GRAPH = ("/bin/sh", "-c", "printf '[\\n]\\n'; exec sleep 3600")

# Minimal fake worker speaking mei.channels.voice.wire JSON lines on stdin/stdout.
FAKE_WORKER = r"""
import json, sys, time
from mei.channels.voice import wire

script = json.loads(sys.argv[1])
listens = iter(script.get("listens", []))
fail_mic = script.get("fail_mic", "")

def emit(ev):
    sys.stdout.buffer.write(wire.encode(ev))
    sys.stdout.buffer.flush()

for raw in sys.stdin.buffer:
    if not raw.strip():
        continue
    cmd = wire.command(raw)
    if isinstance(cmd, wire.Load):
        emit(wire.Ready(stt="kroko", tts="piper", device="cpu", version=wire.VERSION))
    elif isinstance(cmd, wire.Listen):
        emit(wire.Listening())
        action = next(listens, {"kind": "no_speech"})
        if action.get("delay"):
            time.sleep(action["delay"])
        if action["kind"] == "final":
            emit(wire.Partial(text=action["text"]))
            emit(wire.Final(text=action["text"]))
        elif action["kind"] == "no_speech":
            emit(wire.NoSpeech())
    elif isinstance(cmd, wire.Say):
        emit(wire.Speaking())
    elif isinstance(cmd, wire.End):
        emit(wire.Spoken(stopped=False))
    elif isinstance(cmd, wire.StopSpeaking):
        emit(wire.Spoken(stopped=True))
    elif isinstance(cmd, wire.Suspend):
        emit(wire.Suspended())
    elif isinstance(cmd, wire.MeasureMic):
        if fail_mic:
            emit(wire.Failed(part="microphone", message=fail_mic, ended=False))
        else:
            emit(wire.MicLevel(db=-18.0, peak_db=-10.0, clipped_pct=0.0))
    elif isinstance(cmd, wire.Quit):
        break
"""


def _dummy_models(tmp_path: Path) -> Path:
    root = tmp_path / "models"
    for m in (SILERO, KROKO, PIPER["amy"]):
        p = root / m.folder
        if m.folder.endswith(".onnx"):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"")
        else:
            p.mkdir(parents=True, exist_ok=True)
    return root


def _controller(tmp_path: Path, h: Harness, script: dict) -> tuple[VoiceController, list[tuple[str, dict]]]:
    seen: list[tuple[str, dict]] = []
    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(FAKE_WORKER, encoding="utf-8")
    argv = [sys.executable, str(worker_py), json.dumps(script)]
    v = VoiceController(
        h.engine,
        lambda kind, payload: seen.append((kind, payload)),
        lambda *_: argv,
        _dummy_models(tmp_path),
        gpu_engine_for=lambda *_: None,
        pw_dump=QUIET_GRAPH,
        initially_locked=False,
    )
    h.engine.publisher = EventBus(h.rec, v)
    return v, seen


def _states(seen: list[tuple[str, dict]]) -> list[str]:
    return [p["state"] for kind, p in seen if kind == "voice.state"]


async def _until(check, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.02)


async def test_fake_worker_question_answers_out_loud_and_follows_up(tmp_path: Path):
    h = Harness(tmp_path, script=[{"text": "It will be sunny tomorrow."}])
    v, seen = _controller(tmp_path, h, {"listens": [{"kind": "final", "text": "What is the weather?"}]})
    await v.apply(VoiceSettings(enabled=True))
    await v.wait_ready()
    await v.listen(None)
    await _until(lambda: "speaking" in _states(seen) and _states(seen)[-1] == "idle")
    convs = repo.list_conversations(h.store)
    assert len(convs) == 1
    user = next(m for m in repo.history(h.store, convs[0]["id"]) if m["role"] == "user")
    assert user["content"] == "What is the weather?" and user["metadata"]["source"] == "voice"
    await v.stop()


async def test_fake_worker_saying_cancel_stops_task_without_calling_model_again(tmp_path: Path):
    long_reply = "Here is a very long answer that keeps going. " * 25
    h = Harness(tmp_path, script=[{"text": long_reply}], delay_ms=100, chunk_chars=8)
    v, seen = _controller(tmp_path, h, {
        "listens": [
            {"kind": "final", "text": "Tell me a long story."},
            {"kind": "final", "text": "Cancel that.", "delay": 0.1},
        ]
    })
    await v.apply(VoiceSettings(enabled=True, speak_replies=False))
    await v.wait_ready()
    await v.listen(None)
    await _until(lambda: len(repo.list_conversations(h.store)) == 1)
    [conv] = repo.list_conversations(h.store)
    task = repo.latest_task_for_conversation(h.store, conv["id"])
    assert task is not None
    await _until(lambda: repo.task(h.store, task["id"])["state"] == "CANCELLED")
    assert len(h.requests()) == 1
    await v.stop()


async def test_fake_worker_screen_lock_suspends_and_check_mic_fails_fast_on_error(tmp_path: Path):
    h = Harness(tmp_path, script=[{"text": "Hi."}])
    v, seen = _controller(tmp_path, h, {"fail_mic": "device unplugged"})
    await v.apply(VoiceSettings(enabled=True))
    await v.wait_ready()

    with pytest.raises(ProtocolError, match="device unplugged"):
        await asyncio.wait_for(v.check_mic(), timeout=3.0)

    await v.set_locked(True)
    await _until(lambda: _states(seen)[-1] == "suspended")
    with pytest.raises(ProtocolError):
        await v.listen(None)
    await v.set_locked(False)
    await _until(lambda: _states(seen)[-1] == "idle")
    await v.stop()
