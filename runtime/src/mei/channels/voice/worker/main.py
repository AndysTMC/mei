"""The voice worker (§5.4, decision 0017): microphone, speakers, and the local voice models, in a
jail with no network and no files of the person's (jail.py). It decides nothing about tasks: the
core tells it to listen and what to say, and it reports what it hears.

    python -m mei.channels.voice.worker  (JSON lines: commands on stdin, events on stdout; wire.py)

Only one thing reads the microphone at a time: listening, the barge-in watch while speaking, or
the wake word while armed. Barge-in and wake hand the open microphone straight to listening, with
the audio they already heard, so the first words aren't lost. The barge-in watch hears the
microphone through PipeWire's echo canceller when that is on and available (decision 0024), so
Mei's own voice from the speakers doesn't count as talking over it.
"""

import asyncio
import collections
import contextlib
import logging
import math
import os
import socket
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import msgspec
import numpy as np

from mei.ops.runtime import spawn
from mei.ops.runtime import need

from .. import wire
from ..audio.pipewire import EchoCancelledSource, PipeWireSink, PipeWireSource, echo_canceller_missing, output_into_ears
from ..audio.recorded import CaptureSink, RecordedSource
from ..audio.types import CHUNK, SAMPLE_RATE, AudioSink, AudioSource, Speech, VoiceError, level_db, loudness
from . import builders as build, local, pipeline, remote
from .gpu_speaker import GpuKokoro

log = logging.getLogger("mei.voice")
BARGE_GRACE_S = 0.3  # after speech starts, before talking over it counts (the Hermes lesson, §11.4)
BARGE_SPEECH_S = 0.2  # speech this long stops Mei
PREROLL_S = 0.8  # of the barge-in or wake audio, handed to listening
# The barge-in watch reads Silero's own 32 ms windows, so it decides as soon as the speech has
# lasted long enough rather than at the end of a 100 ms chunk: ~50 ms sooner (decision 0024).
BARGE_CHUNK = local.VAD_WINDOW


@dataclass
class _Rig:
    """What one Load builds: made together, used together, and replaced together by the next Load."""
    config: wire.Load
    source: AudioSource
    barge_source: AudioSource  # the barge-in watch's: echo-cancelled, when that runs
    vad: local.SileroVad
    wake: local.SherpaWake | None
    listener: pipeline.Listener
    speaker: pipeline.Speaker
    # Speech outside any conversation, on a stream of its own (decision 0030): the tone and
    # check-ins while Mei works, and a reply's Read aloud. No Speaking or Spoken, nothing to
    # talk over, no listening after.
    aside: pipeline.Speaker


class Worker:
    def __init__(self, out=None) -> None:
        self._out = out or sys.stdout.buffer
        self._rig: _Rig | None = None  # None until the first Load succeeds
        self._reading: str | None = None  # the message Read aloud is reading
        self._said_no_barge = False  # said once per load why talking over Mei is off
        self._tts = None  # what speaks: warmed when listening starts
        self._gpu_note = ""
        self._mic_task: asyncio.Task | None = None  # whatever holds the microphone now
        self._mic_job = ""  # "listen", "wake", or "barge" while _mic_task runs
        self._armed = False
        self._suspended = False
        self._link = remote.CoreLink(self.emit)  # cloud speech, through the core
        self._handlers: dict[type[wire.Command], Callable[[Any], Awaitable[None]]] = {
            wire.Load: self._load,
            wire.Listen: self._on_listen,
            wire.DoneTalking: self._on_done_talking,
            wire.CancelListen: self._on_cancel_listen,
            wire.Say: self._on_say,
            wire.End: self._on_end,
            wire.Cue: self._on_cue,
            wire.ReadAloud: self._on_read_aloud,
            wire.StopReading: self._on_stop_reading,
            wire.StopSpeaking: self._on_stop_speaking,
            wire.Arm: self._on_arm,
            wire.Suspend: self._on_suspend,
            wire.Resume: self._on_resume,
            wire.Diagnose: self._on_diagnose,
            wire.Transcript: self._on_cloud_answer,
            wire.Audio: self._on_cloud_answer,
            wire.MeasureMic: self._on_measure_mic,
        }

    def emit(self, event: wire.Event) -> None:
        self._out.write(wire.encode(event))
        self._out.flush()

    # ── Commands ─────────────────────────────────────────────────────────────

    async def handle(self, cmd: wire.Command) -> bool:
        """Act on one command. False: quit."""
        if isinstance(cmd, wire.Quit):
            await self._release_mic()
            await self._speaker_stop()
            await self._aside_stop()
            await self._close_tts()
            return False
        handler = self._handlers.get(type(cmd))
        if handler is not None:
            await handler(cmd)
        return True

    async def _on_listen(self, cmd: wire.Listen) -> None:
        if (rig := self._active()) is None:
            return
        await self._aside_stop()  # Live starting ends Read aloud
        if await self._speaker_stop():  # talking while Mei speaks: it stops for you
            self.emit(wire.Spoken(stopped=True))
        await self._take_mic("listen", self._listen(rig, no_speech_s=cmd.no_speech_s, continuous=cmd.continuous))

    async def _on_done_talking(self, _cmd: wire.DoneTalking) -> None:
        if self._rig is not None:
            self._rig.listener.finish()

    async def _on_cancel_listen(self, _cmd: wire.CancelListen) -> None:
        await self._release_mic()
        self.emit(wire.Cancelled())  # after everything the listening it stopped said
        self._rearm()

    async def _on_say(self, cmd: wire.Say) -> None:
        if (rig := self._active()) is None or not cmd.text.strip():
            return
        if self._reading is not None:
            await self._aside_stop()  # a spoken answer takes over from Read aloud
        rig.speaker.say(cmd.text, local_only=cmd.local_only)

    async def _on_end(self, _cmd: wire.End) -> None:
        if (rig := self._active()) is not None:
            rig.speaker.end()

    async def _on_cue(self, cmd: wire.Cue) -> None:
        if (rig := self._active()) is None or rig.speaker.pending or self._reading is not None:
            return
        rig.aside.say(cmd.text or tone())
        rig.aside.end()

    async def _on_read_aloud(self, cmd: wire.ReadAloud) -> None:
        if (rig := self._active()) is None:
            return
        await self._aside_stop()
        self._reading = cmd.id
        for sentence in (s for s in cmd.sentences if s.strip()):
            rig.aside.say(sentence, local_only=cmd.local_only)
        rig.aside.end()

    async def _on_stop_reading(self, _cmd: wire.StopReading) -> None:
        await self._aside_stop()

    async def _on_stop_speaking(self, _cmd: wire.StopSpeaking) -> None:
        if await self._speaker_stop():
            self.emit(wire.Spoken(stopped=True))
        self._rearm()

    async def _on_arm(self, cmd: wire.Arm) -> None:
        self._armed = cmd.on and self._rig is not None and self._rig.wake is not None
        if self._armed:
            self._rearm()
        elif self._mic_job == "wake":
            await self._release_mic()

    async def _on_suspend(self, _cmd: wire.Suspend) -> None:
        self._suspended = True
        await self._release_mic()
        await self._speaker_stop()
        await self._aside_stop()
        self.emit(wire.Suspended())

    async def _on_resume(self, _cmd: wire.Resume) -> None:
        self._suspended = False
        self._rearm()

    async def _on_diagnose(self, _cmd: wire.Diagnose) -> None:
        self.emit(diagnose())

    async def _on_cloud_answer(self, cmd: wire.Transcript | wire.Audio) -> None:
        self._link.answer(cmd)

    async def _on_measure_mic(self, cmd: wire.MeasureMic) -> None:
        if (rig := self._active()) is not None:
            await self._take_mic("measure", self._measure(rig, cmd.seconds))

    def _note_gpu(self, message: str) -> None:
        if message != self._gpu_note:  # once per cause, not once per sentence
            self._gpu_note = message
            self.emit(wire.Failed(part="speech", message=message))

    async def _close_tts(self) -> None:
        tts, self._tts = self._tts, None
        if isinstance(tts, GpuKokoro):
            await tts.close()

    def _active(self) -> _Rig | None:
        """The rig, for a command that needs voice running: None (and why, if nothing is loaded)
        when it can't be acted on."""
        if self._rig is None:
            self.emit(wire.Failed(part="voice", message="not loaded"))
            return None
        return None if self._suspended else self._rig

    async def _load(self, cfg: wire.Load) -> None:
        root = Path(cfg.models)
        await self._release_mic()  # nothing keeps recording through the sources being replaced
        await self._speaker_stop()  # nor speaking through the speakers being replaced
        await self._aside_stop()
        await self._close_tts()
        self._rig = None
        self._gpu_note = ""
        try:
            vad = local.SileroVad(root)
            stt = build.stt(cfg, root, self._link)
            tts, device, note = build.tts(cfg, root, self._link, self._note_gpu)
            turn = build.turn(cfg)
            denoiser = build.denoiser(cfg, root)
            wake = local.SherpaWake(root, Path("/tmp"), cfg.wake_threshold) if cfg.wake else None
        except VoiceError as e:
            self.emit(wire.Failed(part=e.part, message=e.message, ended=True, unloaded=True))
            return
        except Exception as e:  # noqa: BLE001  a model that won't load: say which part, keep running
            self.emit(wire.Failed(part="voice", message=str(e)[:300], ended=True, unloaded=True))
            return
        source: AudioSource = RecordedSource(Path(cfg.source_file), cfg.source_realtime) if cfg.source_file \
            else PipeWireSource(cfg.mic)
        barge_source, echo_note = source, ""
        if cfg.barge_in and cfg.echo_cancel and not cfg.source_file:
            if missing := echo_canceller_missing():
                echo_note = f"{missing}, so talking over Mei works with earphones only"
            else:
                barge_source = EchoCancelledSource(cfg.mic, cfg.output)
        sink: AudioSink = CaptureSink(Path(cfg.sink_file)) if cfg.sink_file else PipeWireSink(cfg.output)
        aside_sink: AudioSink = CaptureSink(Path(cfg.sink_file + ".aside")) if cfg.sink_file \
            else PipeWireSink(cfg.output)
        ep = pipeline.Endpointing(end_silence_s=cfg.end_silence_s, no_speech_s=cfg.quiet_s)
        listener = pipeline.Listener(
            source, vad, stt, ep, turn, denoiser,
            on_heard=lambda chunk: self.emit(wire.Loudness(source="mic", levels=loudness(chunk, SAMPLE_RATE))))
        speaker = pipeline.Speaker(tts, sink, on_start=self._spoke, on_done=self._spoken,
                                   on_error=lambda e: self.emit(wire.Failed(part=e.part, message=e.message)),
                                   on_play=lambda s: self.emit(wire.Loudness(source="mei",
                                                                             levels=loudness(s.samples, s.rate))))
        aside = pipeline.Speaker(tts, aside_sink, on_start=self._aside_started, on_done=self._aside_done,
                                 on_error=lambda e: self.emit(wire.Failed(part=e.part, message=e.message)))
        self._rig = _Rig(config=cfg, source=source, barge_source=barge_source, vad=vad, wake=wake,
                         listener=listener, speaker=speaker, aside=aside)
        self._tts = tts
        self._said_no_barge = False
        self._suspended = cfg.suspended
        self._armed = cfg.wake and cfg.armed and wake is not None
        self.emit(wire.Ready(stt=stt.name, tts=tts.name, device=device, note="; ".join(n for n in (note, echo_note) if n),
                             wake=wake is not None, echo_cancel=barge_source is not source, version=wire.VERSION))
        self._rearm()

    # ── The microphone ───────────────────────────────────────────────────────

    async def _take_mic(self, job: str, work) -> None:
        await self._release_mic()
        self._hand_mic(job, work)

    def _hand_mic(self, job: str, work) -> None:
        """Give the (possibly open) microphone to `work` without closing it."""
        self._mic_job = job
        task = self._mic_task = asyncio.ensure_future(work)
        task.add_done_callback(self._mic_done)

    def _mic_done(self, task: asyncio.Task) -> None:
        """A microphone job that crashed says so, rather than vanishing."""
        if task.cancelled() or task.exception() is None:
            return
        log.error("voice: %s failed", task.get_name(), exc_info=task.exception())
        self.emit(wire.Failed(part="voice", message=str(task.exception())[:300]))

    async def _release_mic(self) -> None:
        task, self._mic_task, self._mic_job = self._mic_task, None, ""
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._rig is not None:
            for source in {self._rig.source, self._rig.barge_source}:
                await source.stop()

    async def _release_mic_if(self, job: str) -> None:
        if self._mic_job == job:
            await self._release_mic()

    def _rearm(self) -> None:
        """Back to waiting for the wake word, if it is on and nothing else holds the microphone."""
        rig = self._rig
        if rig is not None and rig.wake is not None and self._armed and not self._suspended \
                and self._mic_task is None and not rig.speaker.speaking and not rig.aside.pending:
            self._hand_mic("wake", self._wait_for_wake(rig, rig.wake))

    async def _listen(self, rig: _Rig, preroll: list | None = None, source: AudioSource | None = None,
                      no_speech_s: float | None = None, continuous: bool = False) -> None:
        """One utterance, from `source` if given (the open one barge-in heard it on); or, if
        `continuous`, one after another on the open microphone until the person says they're done
        (dictation: the microphone stays open across pauses, decision 0026)."""
        task = asyncio.current_task()
        source = source or rig.source
        rig.listener.begin()
        self.emit(wire.Listening())
        if self._tts is not None:
            self._tts.warm()  # wake the GPU while the person talks
        try:
            while True:
                async for heard in rig.listener.listen(preroll, source, no_speech_s, keep_open=continuous):
                    match heard:
                        case pipeline.SpeechStarted():
                            self.emit(wire.SpeechStarted())
                        case pipeline.Partial(text=text):
                            self.emit(wire.Partial(text=text))
                        case pipeline.Final(text=text):
                            self.emit(wire.Final(text=text))
                        case pipeline.NoSpeech():
                            self.emit(wire.NoSpeech())
                if not continuous or rig.listener.finished:
                    break
                preroll = None
        except VoiceError as e:
            self.emit(wire.Failed(part=e.part, message=e.message, ended=True))
        finally:
            if continuous:
                await source.stop()
            if self._mic_task is task:
                self._mic_task, self._mic_job = None, ""
        self._rearm()

    async def _measure(self, rig: _Rig, seconds: float) -> None:
        """The microphone's level in silence: an overdriven input (spike 0c: silence at −3 dB, a
        fifth of it clipped) breaks voice detection. Only numbers leave; the audio is dropped."""
        task = asyncio.current_task()
        got, total = [], int(seconds * SAMPLE_RATE)
        try:
            await rig.source.start()
            async for chunk in rig.source.chunks():
                got.append(chunk)
                if sum(len(c) for c in got) >= total:
                    break
        except VoiceError as e:
            self.emit(wire.Failed(part=e.part, message=e.message, ended=True))
            return
        finally:
            if self._mic_task is task:
                self._mic_task, self._mic_job = None, ""
            await rig.source.stop()
        audio = np.concatenate(got) if got else np.zeros(1, np.float32)
        peak = float(np.max(np.abs(audio)))
        self.emit(wire.MicLevel(db=round(level_db(audio), 1), peak_db=round(float(20 * np.log10(peak + 1e-9)), 1),
                                clipped_pct=round(100 * float(np.mean(np.abs(audio) >= 0.99)), 2)))
        self._rearm()

    async def _wait_for_wake(self, rig: _Rig, wake: local.SherpaWake) -> None:
        task = asyncio.current_task()
        heard = None
        try:
            heard = await self._watch(pipeline.WakeGate(rig.vad, wake).heard, rig.source)
        except VoiceError as e:
            self.emit(wire.Failed(part=e.part, message=e.message))
        finally:
            if heard is None:
                await rig.source.stop()
                if self._mic_task is task:
                    self._mic_task, self._mic_job = None, ""
        if heard is not None:
            wake.reset()
            self.emit(wire.Woke())
            self._hand_mic("listen", self._listen(rig, heard))

    async def _watch_barge_in(self, rig: _Rig) -> None:
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()

        def talking_over(chunk) -> bool:
            if loop.time() - rig.speaker.started_at < BARGE_GRACE_S:
                rig.vad.reset()  # speech (or Mei's echo) in the grace window doesn't count
                return False
            rig.vad.is_speech(chunk)
            return rig.vad.speaking_for() >= BARGE_SPEECH_S

        rig.vad.reset()
        source = rig.barge_source
        handed = False
        try:
            ears = await output_into_ears(rig.config.output)
            if isinstance(source, EchoCancelledSource) and ears:
                source = rig.source  # no echo to cancel, and the canceller would only slow barge-in down
            if source is rig.source and not ears and not rig.config.sink_file:
                # Speakers and the plain microphone: Mei would hear itself and stop at its own first words,
                # then take them for the person's (decision 0035). It needs earphones or the canceller.
                if not self._said_no_barge:
                    self._said_no_barge = True
                    self.emit(wire.Failed(part="talking over Mei", message="it needs earphones, or Cancel echo from "
                                          "speakers turned on: through speakers Mei would hear itself"))
                return
            try:
                heard = await self._watch(talking_over, source, BARGE_CHUNK)
            except VoiceError as e:
                heard = None
                if isinstance(source, EchoCancelledSource):
                    source.failure = e.message
            if heard is not None:
                if self._mic_task is task:
                    self._mic_job = "barge_stopping"  # keep _after_speaking from cancelling the hand-off
                await rig.speaker.stop()
                self.emit(wire.BargeIn())
                handed = True
                self._hand_mic("listen", self._listen(rig, heard, source))
            elif isinstance(source, EchoCancelledSource) and source.failure:
                # From the next reply on, the plain microphone, as without echo cancellation: right
                # with earphones. Not for this reply: with speakers, Mei would hear itself at once.
                await source.stop()
                rig.barge_source = rig.source
                self.emit(wire.Failed(part="echo cancellation",
                                      message=f"{source.failure}, so talking over Mei works with earphones only"))
        finally:
            if not handed:
                await source.stop()
                if self._mic_task is task:
                    self._mic_task, self._mic_job = None, ""

    async def _watch(self, hit, source: AudioSource, samples: int = CHUNK) -> list | None:
        """Read `source` in chunks of `samples` until `hit(chunk)`; returns the recent audio, the
        microphone still open for listening. None if the microphone closed first."""
        recent: collections.deque = collections.deque(maxlen=math.ceil(PREROLL_S * SAMPLE_RATE / samples))
        await source.start()
        async for chunk in source.chunks(samples):
            recent.append(chunk)
            if hit(chunk):
                return list(recent)
        return None

    # ── Speaking ─────────────────────────────────────────────────────────────
    # The speakers' callbacks: a speaker exists only inside a rig, so one is loaded when they run.

    def _spoke(self) -> None:
        rig = need(self._rig)
        self.emit(wire.Speaking())
        spawn(self._aside_stop())  # an answer starting ends the tone or a check-in
        if self._mic_job == "wake":
            spawn(self._release_then_watch(rig))
        elif rig.config.barge_in and self._mic_task is None:
            self._hand_mic("barge", self._watch_barge_in(rig))

    async def _release_then_watch(self, rig: _Rig) -> None:
        await self._release_mic_if("wake")  # no wake word while Mei talks; talking over it is barge-in's job
        if self._rig is rig and rig.config.barge_in and rig.speaker.speaking and self._mic_task is None:
            self._hand_mic("barge", self._watch_barge_in(rig))

    def _aside_started(self) -> None:
        if self._reading is not None:
            self.emit(wire.Reading(id=self._reading))
        if self._mic_job == "wake":  # "Hey Mei" doesn't listen to Mei reading
            spawn(self._release_mic_if("wake"))

    def _aside_done(self) -> None:
        read_id, self._reading = self._reading, None
        if read_id is not None:
            self.emit(wire.ReadDone(id=read_id))
        self._rearm()

    async def _aside_stop(self) -> None:
        """Silence the tone, a check-in, or Read aloud (which then says it was stopped)."""
        if self._rig is None:
            return
        if self._rig.aside.pending:
            await self._rig.aside.stop()
        read_id, self._reading = self._reading, None
        if read_id is not None:
            self.emit(wire.ReadDone(id=read_id, stopped=True))

    def _spoken(self) -> None:
        self.emit(wire.Spoken())
        spawn(self._after_speaking())

    async def _after_speaking(self) -> None:
        if self._mic_job == "barge":  # the barge-in watch has nothing left to watch
            await self._release_mic()
        self._rearm()

    async def _speaker_stop(self) -> bool:
        """Stop a reply, even one whose first sentence is still being synthesized. True: there was one."""
        if self._rig is None or not self._rig.speaker.pending:
            return False
        if self._mic_job == "barge":
            await self._release_mic()
        await self._rig.speaker.stop()
        return True


def tone(rate: int = 24_000) -> Speech:
    """Mei heard you and is working: two soft notes, a fifth apart, faded in and out (~0.3 s, quiet)."""
    notes = []
    for hz in (587.33, 880.0):  # D5, A5
        t = np.arange(int(0.14 * rate)) / rate
        fade = np.minimum(1.0, np.minimum(t, t[::-1]) / 0.03)
        notes.append((0.06 * np.sin(2 * np.pi * hz * t) * fade).astype(np.float32))
    return Speech(np.concatenate(notes), rate)


def diagnose() -> wire.Diagnosis:
    """What the worker can reach from where it runs: in its jail, none of these."""
    try:
        socket.create_connection(("1.1.1.1", 53), timeout=1).close()
        network = True
    except OSError:
        network = False
    home = os.environ.get("MEI_PERSON_HOME", "")
    runtime = f"/run/user/{os.getuid()}"
    return wire.Diagnosis(network=network,
                          home_visible=bool(home) and any(os.path.exists(os.path.join(home, p))
                                                          for p in ("Documents", "Downloads", ".ssh", ".config")),
                          session_bus=os.path.exists(f"{runtime}/bus"),
                          pulse_socket=os.path.exists(f"{runtime}/pulse/native"))


async def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="voice worker: %(message)s")
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=wire.MAX_LINE)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    worker = Worker()
    while True:
        try:
            line = await reader.readline()
        except ValueError as e:
            worker.emit(wire.Failed(part="protocol", message=str(e)[:200]))
            break
        if not line:
            break
        try:
            cmd = wire.command(line)
        except msgspec.DecodeError as e:
            worker.emit(wire.Failed(part="protocol", message=str(e)[:200]))
            continue
        if not await worker.handle(cmd):
            break
    await worker.handle(wire.Quit())
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
