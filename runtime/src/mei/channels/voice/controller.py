"""Voice in the core (§11.2, decision 0017): runs the voice worker, turns what the person says into
requests, and speaks the replies.

The person presses the voice shortcut (or the voice button, or says "Hey Mei"); what they say
becomes an ordinary request, marked as spoken, so the model answers briefly; the reply's text is
spoken sentence by sentence as it streams. "Stop" or "cancel that" is matched here, not by the
model, and stops the task.

Listening goes on until the person ends it (decision 0026): a conversation listens again after
each reply. Started with the voice button, it goes on until closed; started with the shortcut or
"Hey Mei", until 30 s pass with nothing said. Dictation (the mic) keeps writing what's said into
the message box, across pauses, until the mic is pressed again. Pressing again while someone talks
sends what they said at once; pressing with nothing said closes it. The microphone is closed while
the screen is locked, and while another app records; listening comes back after both.

Pure session/capture/lock state transitions live in `state.py` (`VoiceSessionState`).
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from mei.agent.context.assembler import is_cloud, metadata_is_local, ran_locally
from mei.domain.ports import ScreenLockTarget
from mei.domain.states import TERMINAL
from mei.memory.store import agent, repo
from mei.memory.store.db import new_id
from mei.ops.logging import redact
from mei.ops.runtime import spawn
from mei.protocol import (Attachment, Envelope, ProtocolError, ProviderConfig, ResolveApprovalArgs, SubmitInputArgs,
                          TaskCommandArgs, VoiceSettings)
from mei.tools.os.run import ToolFailed
from mei.tools.os.sound import SOURCE, Wpctl, audio_devices

from . import jail, wire
from .audio import mic_users
from .audio.mic_users import MicUsers
from .audio.types import VoiceError
from .cloud import TTS, CloudSpeech
from .models import registry as engines
from .models.registry import KOKORO_VOICES, PIPER, have, kokoro_label, models_dir
from .models.store import GPU_ENGINE, ModelStore
from .state import QUIET_S, Session, VoiceSessionState, Waiting
from .text import cleanup
from .text.replies import CONFIRM, DECLINE, STOP, Replies, Sentences
from .worker import remote

log = logging.getLogger("mei.voice")
FOLLOW_UP_WINDOW_S = 300  # the wake word continues the last spoken conversation within this time
RESTARTS = (1.0, 5.0, 30.0)  # back-off when the worker dies
CLOUD_FALLBACK = {"hearing": "this computer wrote down what you said", "speaking": "Mei spoke with this computer's voice"}
OVERDRIVEN_DB = -20.0  # silence louder than this, or any real clipping, breaks voice detection (spike 0c)
OVERDRIVEN_CLIP_PCT = 0.5
FIXED_LEVEL_PCT = 50  # spike 0c: the laptop mic was clean at 51 %

PAUSED_NOTE = "Paused while another app uses the microphone"
MIC_USERS_NOTES = (PAUSED_NOTE, "Mei can't make way for other apps recording")
BOOST_FRESH_S = 60.0  # the words Mei listens for are gathered again after this, when listening starts


class VoiceController(ScreenLockTarget):
    """Core-side orchestrator for the jailed voice worker, PipeWire contention, cloud speech, and replies."""

    def __init__(self, engine, emit: Callable[[str, dict], None],
                 argv: Callable[[VoiceSettings, Path, Path | None], list[str]], models: Path | None = None,
                 load_extra: dict | None = None, cloud: CloudSpeech | None = None,
                 client: httpx.AsyncClient | None = None,
                 gpu_engine_for: Callable[[str, str], Path | None] = jail.gpu_engine_for,
                 pw_dump: tuple[str, ...] = mic_users.ARGV,
                 *, initially_locked: bool = True) -> None:
        self._engine = engine
        self._gpu_engine_for = gpu_engine_for
        self._gpu_engine: Path | None = None
        self._cloud = cloud
        self._mic_level: asyncio.Future | None = None
        self._emit = emit
        self._argv = argv
        self._models = models or models_dir()
        self._store = ModelStore(self._models, client, lambda: self.apply(self._settings))
        self._load_extra = load_extra or {}
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._apply_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._lock_io = asyncio.Lock()
        self._settings = VoiceSettings()
        self._state = VoiceSessionState(initially_locked=initially_locked)
        self._restarts = 0
        self._version_restarted = False
        self._cloud_tasks: set[asyncio.Task] = set()
        self._stt_tasks: set[asyncio.Task] = set()
        self._ready = asyncio.Event()
        self._mic_users = MicUsers(self._others_recording, self._mic_users_trouble, pw_dump)
        self._replies = Replies(engine, self._say, self._say_end)
        self._cleanup = cleanup.default_chain()
        self._boost_at = -BOOST_FRESH_S
        self._boost_cache: dict[str, list[str]] | None = None
        self._on_event: dict[type[wire.Event], Callable[[Any], Awaitable[None]]] = {
            wire.Cancelled: self._on_cancelled, wire.Ready: self._on_ready, wire.Failed: self._on_failed,
            wire.Listening: self._on_listening, wire.SpeechStarted: self._on_speech_started,
            wire.Partial: self._on_partial, wire.Final: self._on_final, wire.NoSpeech: self._on_no_speech,
            wire.Speaking: self._on_speaking, wire.Spoken: self._on_spoken, wire.BargeIn: self._on_barge_in,
            wire.Woke: self._on_woke, wire.Reading: self._on_reading, wire.ReadDone: self._on_read_done,
            wire.Suspended: self._on_suspended, wire.Transcribe: self._on_cloud_request,
            wire.Synthesize: self._on_cloud_request, wire.Loudness: self._on_loudness,
            wire.MicLevel: self._on_mic_level,
        }
        self._waiting = Waiting(lambda text: spawn(self._send_quietly(wire.Cue(text=text))))

    # ── State accessors (delegated to VoiceSessionState) ─────────────────────

    @property
    def state(self) -> str:
        return self._state.state

    @state.setter
    def state(self, value: str) -> None:
        self._state.state = value

    @property
    def note(self) -> str:
        return self._state.note

    @note.setter
    def note(self, value: str) -> None:
        self._state.note = value

    @property
    def dictating(self) -> bool:
        return self._state.dictating

    @property
    def reading(self) -> str | None:
        return self._state.reading

    @property
    def _locked(self) -> bool:
        return self._state.locked

    @_locked.setter
    def _locked(self, value: bool) -> None:
        self._state.locked = value

    @property
    def _session(self) -> Session | None:
        return self._state.session

    @_session.setter
    def _session(self, value: Session | None) -> None:
        self._state.session = value

    @property
    def _session_owner(self) -> str | None:
        return self._state.session_owner

    @_session_owner.setter
    def _session_owner(self, value: str | None) -> None:
        self._state.session_owner = value

    @property
    def _dictating(self) -> bool:
        return self._state.dictating

    @_dictating.setter
    def _dictating(self, value: bool) -> None:
        self._state.dictating = value

    @property
    def _attachment(self) -> Attachment | None:
        return self._state.attachment

    @_attachment.setter
    def _attachment(self, value: Attachment | None) -> None:
        self._state.attachment = value

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def apply(self, settings: VoiceSettings) -> None:
        """Start, reload, or stop the worker to match the settings."""
        async with self._apply_lock:
            changed = settings != self._settings
            if settings.boost_words != self._settings.boost_words:
                self._boost_at = -BOOST_FRESH_S
            self._settings = settings
            if not settings.enabled:
                await self.stop(cancel_downloads=False)
                self._set("off")
                return
            try:
                await self._apply(settings, changed)
            finally:
                await self._follow_mic_users()

    async def _apply(self, settings: VoiceSettings, changed: bool) -> None:
        missing = [m.part for m in engines.needed(self._settings, required_only=True) if not have(m, self._models)]
        if missing:
            await self.stop(cancel_downloads=False)
            self._set("unavailable", f"download the voice models first ({', '.join(missing)})")
            return
        if self._proc is None:
            await self._spawn()
        elif self._gpu_engine_for(settings.tts, settings.device) != self._gpu_engine:
            await self.stop(cancel_downloads=False)  # the jail itself changes: the GPU joins or leaves it
            await self._spawn()
        elif changed:
            await self._load()

    def needed(self):
        """The local models these settings use (`models/registry.py`)."""
        return engines.needed(self._settings)

    def _invalidate_capture(self) -> None:
        """Invalidate queued or in-flight cloud STT requests from a revoked listening (SEC-05)."""
        self._state.bump_capture_gen()
        for task in list(self._stt_tasks):
            if not task.done():
                task.cancel()
        self._stt_tasks.clear()

    def _capture_allowed(self, proc: asyncio.subprocess.Process, capture_gen: int) -> bool:
        return self._proc is proc and self._state.capture_allowed(capture_gen)

    def _cancel_cloud_tasks(self) -> None:
        self._invalidate_capture()
        for task in list(self._cloud_tasks):
            if not task.done():
                task.cancel()
        self._cloud_tasks.clear()

    def _clear_session_state(self) -> None:
        self._replies.follow(None)
        read_id = self._state.clear_session()
        if read_id is not None:
            self._emit("voice.reading", {"message_id": read_id, "reading": False})

    def _fail_mic_level(self, message: str) -> None:
        if self._mic_level is not None and not self._mic_level.done():
            self._mic_level.set_exception(ProtocolError("Unavailable", message))

    async def stop(self, *, cancel_downloads: bool = True) -> None:
        # Synchronously close capture admission BEFORE the first await (monitor cleanup / quit drain) (SEC-05).
        self._state.stopping = True
        self._state.awaiting_suspend = False
        self._state.awaiting_reload = False
        self._waiting.stop()
        self._cancel_cloud_tasks()
        self._clear_session_state()
        self._fail_mic_level("voice stopped")
        try:
            if cancel_downloads:
                await self._store.cancel()
            await self._mic_users.stop()
            proc, self._proc = self._proc, None
            reader, self._reader = self._reader, None
            if proc is not None:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.write(wire.encode(wire.Quit()))
                    proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            elif reader is not None and not reader.done():
                reader.cancel()
            if reader is not None:
                await asyncio.gather(reader, return_exceptions=True)
        finally:
            self._state.stopping = False

    async def _spawn(self) -> None:
        self._cancel_cloud_tasks()
        self._clear_session_state()
        self._set("starting")
        self._ready.clear()
        self._gpu_engine = self._gpu_engine_for(self._settings.tts, self._settings.device)
        argv = self._argv(self._settings, self._models, self._gpu_engine)
        try:
            self._proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE,
                                                              stdout=asyncio.subprocess.PIPE,
                                                              stderr=asyncio.subprocess.PIPE, limit=wire.MAX_LINE)
        except OSError as e:
            self._set("unavailable", f"the voice worker couldn't start: {e.strerror}")
            return
        self._reader = asyncio.ensure_future(self._read(self._proc))
        spawn(self._log_stderr(self._proc))
        await self._load()

    async def _load(self) -> None:
        self._invalidate_capture()
        self._state.awaiting_reload = True
        s = self._settings
        stt = "kroko" if s.stt == "local" else "core"
        tts = s.tts if s.tts in ("piper", "kokoro") else "core"
        await self._send(wire.Load(models=str(self._models), stt=stt, tts=tts, voice=s.voice, speaker=s.kokoro_speaker,
                                   speed=s.speed, device=s.device, wake=s.wake_word,
                                   armed=s.wake_word and not self._state.locked and not self._mic_users.others,
                                   suspended=self._state.locked, barge_in=s.barge_in,
                                   echo_cancel=s.echo_cancel,
                                   end_silence_s=s.end_pause_ms / 1000, quiet_s=QUIET_S, mic=s.mic,
                                   output=s.output,
                                   gpu_engine=str(self._gpu_engine or ""), gpu_idle_s=s.gpu_idle_min * 60,
                                   **self._load_extra))

    async def wait_ready(self, timeout: float = 60.0) -> None:
        await asyncio.wait_for(self._ready.wait(), timeout)

    # ── Models, the microphone, the speakers (setup and Settings) ────────────

    def models(self) -> dict:
        cached = self._boost_cache
        boost_lists = (
            {**cached, "yours": [w.strip() for w in self._settings.boost_words if w.strip()]}
            if cached is not None
            else self.boost_words()
        )
        return {"state": self.state, "note": self.note, **self._store.listing(self._settings),
                "voices": voice_choices(), "engines": engines.listing(),
                "boost": boost_lists}

    async def models_async(self) -> dict:
        """Async variant for D-Bus `VoiceModels`: refreshes boost words off the event loop (CR-H07)."""
        await self._fresh_boost()
        return self.models()

    def download(self, ids: list[str]) -> None:
        """Fetch these models in the background (progress in `models()`), then start voice if it is on."""
        self._store.download(ids)

    async def remove(self, ids: list[str]) -> None:
        """Delete downloaded models (or the GPU engine); voice then carries on without them."""
        if GPU_ENGINE in ids and self._gpu_engine is not None:
            self._store.check(ids)
            await self.stop()  # nothing may run from the engine while it is deleted
        await self._store.remove(ids)

    async def check_mic(self, seconds: float = 3.0) -> dict:
        """The microphone's level in silence, and whether it is overdriven. Numbers only."""
        if self._state.locked:
            raise ProtocolError("Unavailable", "the screen is locked")
        if self.state != "idle":
            raise ProtocolError("Unavailable", self.note or f"voice is {self.state}")
        if self._mic_level is not None and not self._mic_level.done():
            raise ProtocolError("Busy", "a microphone check is already running")
        self._mic_level = asyncio.get_running_loop().create_future()
        try:
            await self._send(wire.MeasureMic(seconds=seconds))
            level: wire.MicLevel = await asyncio.wait_for(self._mic_level, seconds + 10)
        except TimeoutError:
            raise ProtocolError("Unavailable", "the microphone didn't answer") from None
        finally:
            self._mic_level = None
        return {"db": level.db, "peak_db": level.peak_db, "clipped_pct": level.clipped_pct,
                "overdriven": level.db > OVERDRIVEN_DB or level.clipped_pct > OVERDRIVEN_CLIP_PCT}

    async def fix_mic(self) -> dict:
        """Lower an overdriven microphone's capture level (the chosen one, or the default), then measure again."""
        try:
            node = SOURCE
            if self._settings.mic:
                mics = (await audio_devices())["mics"]
                found = next((str(d["id"]) for d in mics if d["name"] == self._settings.mic), None)
                if found is None:
                    raise ProtocolError("Unavailable", f"the chosen microphone isn't connected ({self._settings.mic})")
                node = found
            await Wpctl(node=node).set(FIXED_LEVEL_PCT, muted=False)
        except ProtocolError:
            raise
        except Exception as e:  # noqa: BLE001  wpctl missing or refused
            raise ProtocolError("Unavailable", f"couldn't change the microphone's level: {e}") from None
        return await self.check_mic()

    async def devices(self) -> dict:
        """The microphones and speakers to choose from, by node name and label."""
        try:
            found = await audio_devices()
        except ToolFailed as e:
            raise ProtocolError("Unavailable", f"couldn't list audio devices: {e}") from None
        return {key: [{"name": d["name"], "label": d["label"]} for d in found[key]] for key in ("mics", "outputs")}

    async def test_speaker(self) -> None:
        if self._state.locked:
            raise ProtocolError("Unavailable", "the screen is locked")
        await self._send(wire.Cue(text="Hi, this is how I'll sound when I answer you."))

    # ── What the person does ─────────────────────────────────────────────────

    async def listen(self, conversation_id: str | None, *, dictate: bool = False, by: str = "shortcut",
                     owner: str | None = None) -> None:
        """The voice shortcut (`by` "shortcut") or voice button ("button"): talk with Mei;
        `dictate` (the mic button): only to write down what's said. While listening: if someone
        is talking, what they said is sent at once; if not (or when dictating), it ends."""
        if self._state.locked:
            raise ProtocolError("Unavailable", "the screen is locked")
        if self.state == "listening":
            if self._state.session == "dictate":
                self._state.session = None
                self._state.session_owner = None
                await self._follow_mic_users()
            elif not self._state.speech_heard:
                await self._end_session()
            await self._send(wire.DoneTalking())
            return
        if self.state not in ("idle", "speaking", "thinking", "paused"):
            raise ProtocolError("Unavailable", self.note or f"voice is {self.state}")
        if conversation_id != self._state.conversation:
            self._replies.clear_asking()
            if self._state.conversation is not None:
                self._state.attachment = None
        self._state.conversation = conversation_id
        self._state.dictating = dictate
        self._state.session_owner = owner
        await self._fresh_boost()
        await self._start_session("dictate" if dictate else "button" if by == "button" else "quiet")

    async def on_client_detached(self, sender: str) -> None:
        """Cancel button-started Live or dictation capture when its owning Shell client detaches (VOI-102)."""
        if self._state.stopping or not sender:
            return
        if self._state.session_owner == sender and self._state.session in ("button", "dictate"):
            await self.hush()

    async def read_aloud(self, message_id: str, text: str) -> None:
        """A reply's Read aloud (decision 0030): read out on its own, not as Live."""
        if self._state.locked:
            raise ProtocolError("Unavailable", "the screen is locked")
        if self._state.session is not None or self.state in ("listening", "thinking", "speaking", "paused"):
            raise ProtocolError("Busy", "Live is on: end it to hear a reply read aloud")
        if self.state != "idle":
            raise ProtocolError("Unavailable", self.note or f"voice is {self.state}")
        reading = Sentences()
        self._state.reading = message_id
        local_only = self._reply_local_only(message_id=message_id)
        await self._send(wire.ReadAloud(id=message_id, sentences=reading.feed(text + "\n") + reading.flush(),
                                        local_only=local_only))

    async def stop_reading(self) -> None:
        await self._send_quietly(wire.StopReading())

    @property
    def _engine_store(self):
        return None if self._engine is None else self._engine.store

    def boost_words(self) -> dict[str, list[str]]:
        return cleanup.words(self._engine_store, self._settings.boost_words)

    async def _fresh_boost(self) -> None:
        """Gather the words Mei listens for again without touching SQLite from a worker thread (DB-101)."""
        now = time.monotonic()
        if now - self._boost_at < BOOST_FRESH_S and self._boost_cache is not None:
            return
        self._boost_at = now
        try:
            texts = cleanup.collect_store_texts(self._engine_store)
            yours = list(self._settings.boost_words)
            found = await asyncio.to_thread(cleanup.words_from_texts, texts, yours)
        except Exception:  # a broken app file or store: keep the words there were
            log.exception("gathering the words to listen for failed")
            return
        self._boost_cache = found
        self._cleanup = cleanup.default_chain([*found["yours"], *found["learned"], *found["apps"]])

    def attach(self, attachment: Attachment | None) -> None:
        """Files or text dropped on Mei while talking with it: they go with what's said next (None: removed)."""
        self._state.attachment = attachment

    async def hush(self) -> None:
        """Close voice: stop listening or speaking, and listen no more (Esc, Stop, the voice button)."""
        talking, prev_state, should_cancel = self._state.begin_hush()
        for task in list(self._stt_tasks):
            if not task.done():
                task.cancel()
        self._stt_tasks.clear()
        self._replies.follow(None)
        cancel_sent = False
        try:
            await self._follow_mic_users()
            if self._state.reading is not None:
                await self._send_quietly(wire.StopReading())
            if should_cancel:
                cancel_sent = True
                await self._send_cancel_listen()
            if self._proc is not None and (talking or prev_state in ("speaking", "thinking", "paused")):
                await self._send_quietly(wire.StopSpeaking())
            if prev_state in ("listening", "thinking", "paused"):
                self._set("idle")
        except BaseException:
            if should_cancel and not cancel_sent:
                self._state.ack_cancel()
            raise

    def apply_lock(self, locked: bool) -> int:
        """Apply the authoritative screen-lock gate synchronously before any async worker I/O (SEC-06)."""
        epoch = self._state.apply_lock(locked, has_worker=self._proc is not None)
        if locked:
            self._replies.clear_asking()
            for task in list(self._stt_tasks):
                if not task.done():
                    task.cancel()
            self._stt_tasks.clear()
        return epoch

    async def set_locked(self, locked: bool, *, _epoch: int | None = None) -> None:
        """The screen locked or unlocked: apply the gate synchronously, then sync the worker
        serialized by lock epoch so a stalled Resume can never reopen capture after a newer lock."""
        epoch = self.apply_lock(locked) if _epoch is None else _epoch
        async with self._lock_io:
            if epoch != self._state.lock_epoch:
                return
            await self._follow_mic_users()
            if epoch != self._state.lock_epoch or self._proc is None:
                return
            await self._send(wire.Suspend() if locked else wire.Resume())
            if epoch != self._state.lock_epoch or self._state.locked:
                return
            if not locked and self.state == "suspended":
                self._set("idle")
                await self._go_on()

    # ── Listening that goes on (decision 0026) ───────────────────────────────

    async def _start_session(self, session: Session) -> None:
        self._state.session = session
        await self._follow_mic_users()
        await self._mic_users.known()
        await self._go_on(asked=True)

    async def _end_session(self) -> None:
        self._state.session = None
        self._state.session_owner = None
        self._state.dictating = False
        self._state.attachment = None
        await self._follow_mic_users()

    async def _go_on(self, asked: bool = False) -> None:
        if self._state.session is None or self._state.locked or self._proc is None:
            return
        if self._mic_users.others and not asked:
            self._set("paused", PAUSED_NOTE)
            return
        self._state.speech_heard = False
        match self._state.session:
            case "dictate":
                await self._send(wire.Listen(no_speech_s=0, continuous=True))
            case "button":
                await self._send(wire.Listen(no_speech_s=0))
            case "quiet":
                await self._send(wire.Listen(no_speech_s=QUIET_S))

    # ── The worker ───────────────────────────────────────────────────────────

    async def _send(self, cmd: wire.Command) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise ProtocolError("Unavailable", self.note or "voice isn't running")
        try:
            proc.stdin.write(wire.encode(cmd))
            async with self._write_lock:
                if not proc.stdin.is_closing():
                    await proc.stdin.drain()
        except (OSError, ConnectionError, RuntimeError):
            raise ProtocolError("Unavailable", self.note or "voice isn't running") from None

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError as e:
                    log.warning("voice worker output exceeded line limit: %s", e)
                    if proc.returncode is None:
                        proc.kill()
                    break
                if not line:
                    break
                try:
                    event = wire.event(line)
                except Exception:  # noqa: BLE001  a line that isn't an event: log it, keep going
                    log.warning("voice worker said something unexpected: %r", line[:200])
                    continue
                try:
                    await self._on_worker(event)
                except Exception:
                    log.exception("handling a voice event failed")
        finally:
            if not self._state.stopping and self._proc is proc:
                self._proc = None
                self._cancel_cloud_tasks()
                self._clear_session_state()
                self._fail_mic_level("the voice worker stopped")
                spawn(self._restart())

    async def _respawn(self) -> None:
        async with self._apply_lock:
            await self.stop()
            if self._settings.enabled:
                await self._spawn()

    async def _restart(self) -> None:
        if self._restarts >= len(RESTARTS):
            self._set("unavailable", "the voice worker keeps stopping; see the Mei log")
            return
        delay = RESTARTS[self._restarts]
        self._restarts += 1
        self._set("unavailable", f"voice stopped; restarting in {delay:.0f} s")
        await asyncio.sleep(delay)
        async with self._apply_lock:
            if self._settings.enabled and self._proc is None:
                await self._spawn()

    async def _log_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while True:
            try:
                line = await proc.stderr.readline()
            except ValueError:
                log.warning("voice worker stderr line exceeded buffer limit")
                break
            if not line:
                break
            log.info("%s", line.decode("utf-8", "replace").rstrip()[:500])

    async def _on_worker(self, event: wire.Event) -> None:
        if self._state.should_drop_worker_event(event):
            return
        handler = self._on_event.get(type(event))
        if handler is not None:
            await handler(event)

    async def _on_cancelled(self, _event: wire.Cancelled) -> None:
        self._state.ack_cancel()

    async def _on_ready(self, event: wire.Ready) -> None:
        if event.version != wire.VERSION:
            if self._version_restarted:
                self._set("unavailable", "Mei was updated while running: log out and back in to use voice")
                return
            self._version_restarted = True
            log.warning("voice worker speaks %s, the core %s: starting it again", event.version, wire.VERSION)
            spawn(self._respawn())
            return
        self._restarts = 0
        self._state.on_worker_ready()
        self._version_restarted = False
        if self._state.reading is not None:
            self._emit("voice.reading", {"message_id": self._state.reading, "reading": False})
            self._state.reading = None
        note = event.note or ""
        resume = self._state.session is not None and not self._state.locked and self._ready.is_set()
        self._set(self.state if resume else "suspended" if self._state.locked else "idle", note)
        self._ready.set()
        if self._state.locked:
            self._state.awaiting_suspend = True
            await self._send(wire.Suspend())
        if self._mic_users.others:
            await self._send(wire.Arm(on=False))
        if resume:
            await self._go_on()

    async def _on_failed(self, event: wire.Failed) -> None:
        self._state.awaiting_reload = False
        self._fail_mic_level(f"{event.part}: {event.message}")
        if event.part in ("speech", "speaker"):
            self._replies.clear_asking()
        if event.unloaded:
            await self._end_session()
            self._set("unavailable", f"{event.part}: {event.message}")
        elif event.ended and self._ready.is_set():
            await self._end_session()
            self._set("idle", f"{event.part}: {event.message}")
        else:
            self._set("unavailable" if not self._ready.is_set() else self.state, f"{event.part}: {event.message}")
        self._ready.set()

    async def _on_listening(self, _event: wire.Listening) -> None:
        self._state.speech_heard = False
        self._set("listening", "" if self.note == PAUSED_NOTE else None)

    async def _on_speech_started(self, _event: wire.SpeechStarted) -> None:
        self._state.speech_heard = True

    async def _on_partial(self, event: wire.Partial) -> None:
        self._emit("voice.partial", {"text": event.text, "final": False, "dictation": self._state.dictating})

    async def _on_final(self, event: wire.Final) -> None:
        self._state.speech_heard = False
        raw = event.text
        text = self._cleanup(raw).text
        self._emit("voice.partial", {"text": text, "raw": raw, "final": True, "dictation": self._state.dictating})
        if self._state.dictating:
            if self._state.session != "dictate":
                self._state.dictating = False
                self._set("idle")
        else:
            await self._heard(text)

    async def _on_no_speech(self, _event: wire.NoSpeech) -> None:
        heard, self._state.speech_heard = self._state.speech_heard, False
        if self._state.session == "dictate":
            return
        if self._state.session == "quiet" and not heard:
            await self._end_session()
        if self._state.session is None:
            self._state.dictating = False
            self._set("idle")
        else:
            await self._go_on()

    async def _on_speaking(self, _event: wire.Speaking) -> None:
        self._set("speaking")

    async def _on_spoken(self, event: wire.Spoken) -> None:
        self._state.last_spoken_at = time.monotonic()
        if event.stopped:
            self._replies.clear_asking()
            if self._state.session is None:
                self._set("idle")
            return
        armed = self._replies.arm_asking()
        if self._state.session is not None:
            await self._go_on()
        elif armed or self._replies.asking:
            await self._send(wire.Listen())
        else:
            self._set("idle")

    async def _on_barge_in(self, _event: wire.BargeIn) -> None:
        self._replies.follow(None)

    async def _on_woke(self, _event: wire.Woke) -> None:
        await self._fresh_boost()
        if time.monotonic() - self._state.last_spoken_at > FOLLOW_UP_WINDOW_S:
            self._state.conversation = None
            self._state.attachment = None
            self._replies.clear_asking()
        self._state.dictating = False
        self._state.session = "quiet"
        await self._follow_mic_users()

    async def _on_reading(self, event: wire.Reading) -> None:
        self._emit("voice.reading", {"message_id": event.id, "reading": True})

    async def _on_read_done(self, event: wire.ReadDone) -> None:
        if self._state.reading == event.id:
            self._state.reading = None
        self._emit("voice.reading", {"message_id": event.id, "reading": False})

    async def _on_suspended(self, _event: wire.Suspended) -> None:
        self._state.awaiting_suspend = False
        if self._state.locked:
            self._set("suspended")

    async def _on_cloud_request(self, event: wire.Transcribe | wire.Synthesize) -> None:
        proc = self._proc
        if proc is None:
            return
        capture_gen = self._state.capture_gen
        if isinstance(event, wire.Transcribe) and not self._capture_allowed(proc, capture_gen):
            return
        task = asyncio.ensure_future(self._cloud_answer(event, proc, capture_gen))
        self._cloud_tasks.add(task)
        task.add_done_callback(self._cloud_tasks.discard)
        if isinstance(event, wire.Transcribe):
            self._stt_tasks.add(task)
            task.add_done_callback(self._stt_tasks.discard)

    async def _on_loudness(self, event: wire.Loudness) -> None:
        if not self._state.dictating:
            self._emit("voice.level", {"source": event.source, "levels": event.levels, "step_ms": event.step_ms})

    async def _on_mic_level(self, event: wire.MicLevel) -> None:
        if self._mic_level is not None and not self._mic_level.done():
            self._mic_level.set_result(event)

    async def _cloud_answer(self, request: wire.Transcribe | wire.Synthesize,
                            proc: asyncio.subprocess.Process, capture_gen: int) -> None:
        """Answer a worker cloud-speech request in the core, falling back locally on error."""
        s = self._settings
        hearing = isinstance(request, wire.Transcribe)
        note_update: str | None = None
        clear_note = False
        try:
            if hearing and not self._capture_allowed(proc, capture_gen):
                return
            if self._cloud is None:
                raise VoiceError("cloud speech", "isn't available here")
            if isinstance(request, wire.Transcribe):
                text = redact(await self._cloud.transcribe(s.stt, remote.samples(request.pcm)))
                reply: wire.Command = wire.Transcript(id=request.id, text=text)
            else:
                speech = await self._cloud.synthesize(s.tts, request.text, s.cloud_voice)
                reply = wire.Audio(id=request.id, rate=speech.rate, pcm=remote.pcm(speech.samples))
            clear_note = True
        except asyncio.CancelledError:
            return
        except VoiceError as e:
            note_update = f"{e.message}, so {CLOUD_FALLBACK['hearing' if hearing else 'speaking']}"
            reply = (wire.Transcript(id=request.id, error=e.message) if hearing
                     else wire.Audio(id=request.id, error=e.message))
        except Exception as e:  # noqa: BLE001  always answer so the worker never waits 30 s
            msg = str(e)[:200] or type(e).__name__
            note_update = f"{msg}, so {CLOUD_FALLBACK['hearing' if hearing else 'speaking']}"
            reply = (wire.Transcript(id=request.id, error=msg) if hearing
                     else wire.Audio(id=request.id, error=msg))
        if hearing:
            if not self._capture_allowed(proc, capture_gen):
                return
        elif self._proc is not proc or self._state.stopping:
            return
        if clear_note:
            if self._state.cloud_note and self.note == self._state.cloud_note:
                self._set(self.state, "")
            self._state.cloud_note = ""
        elif note_update is not None:
            self._state.cloud_note = note_update
            self._set(self.state, self._state.cloud_note)
        await self._send_quietly(reply)

    async def _heard(self, text: str) -> None:
        """A finished utterance: an answer to an approval Mei read out, stop the task, or ask Mei."""
        approval = self._replies.asking_for(self._state.conversation)
        if approval is not None and (CONFIRM.match(text) or DECLINE.match(text)):
            self._replies.clear_asking()
            try:
                self._engine.resolve_approval(ResolveApprovalArgs(
                    command_id=new_id(), approval_id=approval, decision="allow" if CONFIRM.match(text) else "deny",
                    scope="once"), decided_by="voice")
            except ProtocolError as e:
                self._set("idle", e.message)
                await self._go_on()
                return
            self._set("thinking")
            return
        self._replies.clear_asking()
        running = self._running_task()
        if STOP.match(text):
            if running is not None:
                self._engine.cancel(TaskCommandArgs(command_id=new_id(), task_id=running))
            self._set("idle")
            await self._go_on()
            return
        attachment, self._state.attachment = self._state.attachment, None
        try:
            reply = self._engine.submit_input(SubmitInputArgs(command_id=new_id(), text=text, attachment=attachment,
                                                              conversation_id=self._state.conversation, source="voice"))
        except ProtocolError as e:
            self._state.attachment = attachment
            self._set("idle", e.message)
            await self._go_on()
            return
        self._state.conversation = reply["conversation_id"]
        self._replies.follow(reply["task_id"] if self._settings.speak_replies else None)
        self._set("thinking" if self._replies.task else "idle")
        if self._replies.task is None:
            await self._go_on()

    def _running_task(self) -> str | None:
        if self._state.conversation is None:
            return None
        row = repo.latest_task_for_conversation(self._engine.store, self._state.conversation)
        return row["id"] if row is not None and row["state"] not in TERMINAL else None

    # ── Publisher: the engine's events ───────────────────────────────────────

    def publish(self, events: list[Envelope]) -> None:
        for event in events:
            if event.type == "config.changed":
                spawn(self.apply(repo.get_config(self._engine.store)[1].voice))
            else:
                self._replies.publish(event)

    def publish_ephemeral(self, event: Envelope) -> None:
        self._replies.delta(event)

    def _reply_local_only(self, *, task_id: str | None = None, message_id: str | None = None) -> bool:
        """Return True when a reply must stay off cloud TTS (local model, local-only memory, or sensitive read, VOI-104)."""
        store = self._engine_store
        if store is None:
            return False
        if message_id is not None:
            origin = repo.message_origin(store, message_id)
            if origin is not None:
                msg_task_id, msg_meta = origin
                if msg_task_id:
                    task_id = msg_task_id
                elif msg_meta and metadata_is_local(msg_meta):
                    return True
            else:
                _, cfg = repo.get_config(store)
                ps = cfg.providers.get(cfg.active)
                active_cfg = ProviderConfig(
                    id=cfg.active,
                    model=ps.model if ps else "",
                    url=ps.url if ps else "",
                    options=ps.options if ps else {},
                )
                return not is_cloud(active_cfg)
        if task_id is None:
            return False
        if ran_locally(store, {task_id}):
            return True
        return agent.task_has_sensitive_action(store, task_id)

    def _say(self, sentences: list[str]) -> None:
        local_only = self._reply_local_only(task_id=self._replies.task)
        for sentence in sentences:
            self._write_now(wire.Say(text=sentence, local_only=local_only))

    def _say_end(self) -> None:
        self._write_now(wire.End())

    def _write_now(self, cmd: wire.Command) -> None:
        """Write synchronously to preserve FIFO ordering with hush()/StopSpeaking, then drain."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            log.warning("voice: couldn't send %s: voice isn't running", type(cmd).__name__)
            return
        proc.stdin.write(wire.encode(cmd))

        async def drain() -> None:
            try:
                async with self._write_lock:
                    if proc.stdin is not None and not proc.stdin.is_closing():
                        await proc.stdin.drain()
            except OSError as e:
                log.warning("voice: couldn't drain %s: %s", type(cmd).__name__, e)

        spawn(drain())

    async def _cancel_listen(self) -> None:
        """Stop listening and drop in-flight capture events up to the worker's Cancelled ack."""
        self._invalidate_capture()
        self._state.unanswered_cancels += 1
        await self._send_cancel_listen()

    async def _send_cancel_listen(self) -> None:
        try:
            await self._send(wire.CancelListen())
        except ProtocolError as e:
            self._state.ack_cancel()
            log.warning("voice: couldn't send CancelListen: %s", e.message)

    async def _send_quietly(self, cmd: wire.Command) -> None:
        try:
            await self._send(cmd)
        except ProtocolError as e:
            log.warning("voice: couldn't send %s: %s", type(cmd).__name__, e.message)

    # ── Another app recording: Mei makes way (decisions 0025, 0026) ─────────

    async def _follow_mic_users(self) -> None:
        s = self._settings
        if s.enabled and s.pause_for_apps and not self._state.locked and self._proc is not None \
                and (s.wake_word or self._state.session is not None):
            self._mic_users.start()
        elif self._mic_users.running:
            await self._mic_users.stop()
            if self.note.startswith(MIC_USERS_NOTES):
                self._set(self.state, "")

    def _others_recording(self, others: bool) -> None:
        if self._state.stopping or self._proc is None:
            return
        spawn(self._send_quietly(wire.Arm(on=not others)))
        if others and self._state.session is not None and self.state == "listening":
            spawn(self._make_way())
        elif others:
            self._set(self.state, PAUSED_NOTE)
        elif self.state == "paused":
            spawn(self._go_on())
        elif self.note == PAUSED_NOTE:
            self._set(self.state, "")

    async def _make_way(self) -> None:
        await self._cancel_listen()
        self._set("paused", PAUSED_NOTE)

    def _mic_users_trouble(self, message: str) -> None:
        if message:
            self._set(self.state, f"{MIC_USERS_NOTES[1]}: {message}")
        elif self.note.startswith(MIC_USERS_NOTES[1]):
            self._set(self.state, "")

    def _set(self, state: str, note: str | None = None) -> None:
        changed, state_changed = self._state.transition(state, note)
        if not changed:
            return
        if state_changed:
            if state == "thinking" and self._replies.task is not None:
                self._waiting.start()
            else:
                self._waiting.stop()
        self._emit("voice.state", {"state": self.state, "note": self.note, "conversation_id": self._state.conversation,
                                   "dictating": self._state.dictating})


def voice_choices() -> dict[str, list[dict]]:
    """Who can speak, per speech choice, by the id the settings keep: Piper's voice, Kokoro's speaker
    number, a cloud provider's voice name ("" for its default)."""
    choices = {"piper": [{"id": key, "label": m.part.removeprefix("voice: ")} for key, m in PIPER.items()],
               "kokoro": [{"id": str(i), "label": kokoro_label(v)} for i, v in enumerate(KOKORO_VOICES)]}
    for key, end in TTS.items():
        choices[key] = [{"id": "", "label": f"{end.voice.capitalize()} (default)"}] + [
            {"id": v, "label": v.capitalize()} for v in end.voices]
    return choices
