"""Listening and speaking, built from the parts (parts.py) whatever their backends.

Listening feeds the recognizer everything from the moment it starts (push-to-talk), so nothing is
cut, and ends an utterance after the pause its turn detector asks for (turns.py), then flushes the
recognizer with a tail of silence: without it the last word or two are lost (spike 0c). Speaking synthesizes one sentence
ahead of the one playing, and stops at once on barge-in.
"""

import asyncio
import collections
import contextlib
import math
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import numpy as np

from typing import Protocol

from ..audio.types import (CHUNK, SAMPLE_RATE, AudioSink, AudioSource, Denoiser, Speech, SpeechToText, TextToSpeech, Vad,
                            VoiceError, WakeWord)

# Words a sentence doesn't end on: after them the person is still thinking, so Mei waits longer.
TRAILING = frozenset("""a an and are as at because but by for from if in is like my of on or so than that the then to
uh um was what when where which while who why will with would your""".split())
UNFINISHED_S = 2.5  # how long Mei waits after "and…", "um…", or a single word
WAIT = math.inf  # "they sound mid-thought": no timer


class TurnDetector(Protocol):
    name: str
    # Seconds of this turn's audio the detector wants (the Listener keeps no more than that); 0: none.
    audio_s: float

    def pause_for(self, said: str, audio: np.ndarray) -> float:
        """The person paused after saying `said` (the latest partial text); `audio` is the end of this
        turn's audio, 16 kHz. Returns the seconds of quiet that end the turn, or WAIT."""
        ...


def unfinished(said: str) -> bool:
    """Does what was heard so far sound like it stops mid-thought?"""
    words = said.lower().replace(",", " ").split()
    return len(words) < 2 or words[-1].strip(".!?") in TRAILING


class WordTurn:
    """By the last word: the settings' pause after a finished-sounding sentence, at least
    UNFINISHED_S after one left hanging (decision 0028). A longer setting is never shortened."""

    name = "words"
    audio_s = 0.0

    def __init__(self, base_s: float = 0.8) -> None:
        self.base_s = base_s

    def pause_for(self, said: str, audio: np.ndarray | None = None) -> float:
        return max(self.base_s, UNFINISHED_S) if unfinished(said) else self.base_s


@dataclass(frozen=True)
class SpeechStarted:
    pass


@dataclass(frozen=True)
class Partial:
    text: str


@dataclass(frozen=True)
class Final:
    text: str


@dataclass(frozen=True)
class NoSpeech:
    pass


Heard = SpeechStarted | Partial | Final | NoSpeech


@dataclass(frozen=True)
class Endpointing:
    # The pause that ends an utterance, for the word-list turn detector (turns.py). Settings choose it
    # (0.8 s by default, decision 0028). This default is the mechanism's.
    end_silence_s: float = 0.5
    # Silence fed after the end so the recognizer emits the last words: Kroko drops whole words with
    # under ~1 s (the owner's "ready"/"Monday" in spike 0c); the careful-edit benchmark lost 3 words in
    # 357 with 1.2 s and none with 1.5 s. Fed at once: ~50 ms of compute.
    tail_s: float = 1.5
    no_speech_s: float = 30.0  # waiting for someone to start talking; 0: as long as it takes
    max_s: float = 30.0


class WakeGate:
    """Listening for the wake word cheaply: voice detection runs on everything (~0.45 % of a core),
    the keyword spotter (~2.2 %) only while someone is talking. When a voice starts, the spotter
    first hears the second before it was noticed, so the start of "Hey" isn't lost; it keeps going
    for a second after the voice stops."""

    LOOKBACK_CHUNKS = 10  # ~1 s of 100 ms chunks
    HANGOVER_S = 1.0

    def __init__(self, vad: Vad, wake: WakeWord) -> None:
        self._vad = vad
        self._wake = wake
        self._recent: collections.deque = collections.deque(maxlen=self.LOOKBACK_CHUNKS)
        self._spotting = False
        vad.reset()

    def heard(self, chunk: np.ndarray) -> bool:
        voice = self._vad.is_speech(chunk)
        if self._spotting and self._vad.quiet_for() > self.HANGOVER_S:
            self._spotting = False
        if self._spotting:
            return self._wake.heard(chunk)
        self._recent.append(chunk)
        if not voice:
            return False
        self._spotting = True
        self._wake.reset()
        hit = any([self._wake.heard(c) for c in self._recent])  # every chunk in order, even after a hit
        self._recent.clear()
        return hit


class Listener:
    def __init__(self, source: AudioSource, vad: Vad, stt: SpeechToText, endpointing: Endpointing = Endpointing(),
                 turn: TurnDetector | None = None, denoiser: Denoiser | None = None,
                 on_heard: Callable[[np.ndarray], None] = lambda _chunk: None) -> None:
        self._source = source
        self._on_heard = on_heard  # each chunk as it arrives, cleaned (the Live bar's loudness)
        self._vad = vad
        self._stt = stt
        self._ep = endpointing
        self._turn = turn or WordTurn(endpointing.end_silence_s)
        self._denoiser = denoiser  # noise out before voice detection and the recognizer hear it
        self._done = asyncio.Event()

    def begin(self) -> None:
        """A new listening starts: forget an earlier "done"."""
        self._done.clear()

    def finish(self) -> None:
        """The person says they're done (pressed again): end the utterance now, and listen no more."""
        self._done.set()

    @property
    def finished(self) -> bool:
        return self._done.is_set()

    async def listen(self, preroll: list[np.ndarray] | None = None, source: AudioSource | None = None,
                     no_speech_s: float | None = None, keep_open: bool = False) -> AsyncIterator[Heard]:
        """One utterance. `preroll`: audio already heard (the start of a barge-in), on `source`
        when it isn't the usual microphone (the echo-cancelled one). `no_speech_s`: how long to
        wait for speech (None: the endpointing's; 0: as long as it takes). The microphone is open
        only while this runs, unless `keep_open` (the next utterance follows on it)."""
        source = source or self._source
        wait = self._ep.no_speech_s if no_speech_s is None else no_speech_s
        self._vad.reset()
        if self._denoiser is not None:
            self._denoiser.reset()
        text = self._stt.open()
        heard = False
        said = ""  # the latest partial: how finished it sounds decides how long the pause must be
        pause: tuple[str, float] | None = None  # (said, quiet that ends the turn): asked once per pause and text
        recent: collections.deque = collections.deque(maxlen=max(1, math.ceil(self._turn.audio_s * SAMPLE_RATE / CHUNK)))
        # Bounded pre-speech buffer (~0.8 s): only fed to STT once VAD detects speech (VOI-103).
        pre_speech: collections.deque[np.ndarray] = collections.deque(maxlen=max(1, math.ceil(0.8 * SAMPLE_RATE / CHUNK)))
        total = 0.0
        await source.start()
        try:
            chunks = source.chunks()
            for chunk in map(self._clean, preroll or []):
                if self._turn.audio_s:
                    recent.append(chunk)
                pre_speech.append(chunk)
                if self._vad.is_speech(chunk):
                    heard = True
            if heard:
                yield SpeechStarted()
                for pre in pre_speech:
                    if (partial := await text.accept(pre)) is not None:
                        said = partial
                        yield Partial(partial)
                pre_speech.clear()
            async for chunk in chunks:
                total += len(chunk) / SAMPLE_RATE
                chunk = self._clean(chunk)
                self._on_heard(chunk)
                if not heard:
                    pre_speech.append(chunk)
                    if self._turn.audio_s:
                        recent.append(chunk)
                    if self._vad.is_speech(chunk):
                        heard = True
                        yield SpeechStarted()
                        for pre in pre_speech:
                            if (partial := await text.accept(pre)) is not None:
                                said = partial
                                yield Partial(partial)
                        pre_speech.clear()
                    else:
                        if (wait and total >= wait) or self._done.is_set() or total >= self._ep.max_s:
                            yield NoSpeech()
                            return
                        continue
                else:
                    self._vad.is_speech(chunk)
                    if (partial := await text.accept(chunk)) is not None:
                        said = partial
                        yield Partial(partial)
                    if self._turn.audio_s:
                        recent.append(chunk)
                quiet = self._vad.quiet_for()
                if not quiet:
                    pause = None
                elif pause is None or pause[0] != said:  # the last words can arrive after the quiet began
                    audio = np.concatenate(recent) if recent else np.zeros(0, np.float32)
                    pause = (said, self._turn.pause_for(said, audio))
                if (pause is not None and quiet >= pause[1]) or self._done.is_set():
                    break
                if total >= self._ep.max_s:
                    break
        finally:
            if not keep_open:
                await source.stop()
        if not heard:
            yield NoSpeech()
            return
        tail = np.zeros(int(self._ep.tail_s * SAMPLE_RATE), np.float32)
        await getattr(text, "accept_tail", text.accept)(tail)
        final = await text.finish()
        yield Final(final) if final else NoSpeech()


    def _clean(self, chunk: np.ndarray) -> np.ndarray:
        return chunk if self._denoiser is None else self._denoiser.process(chunk)


class Speaker:
    """Speaks sentences in order. `say` queues one (text, or audio already made: a tone); `end` marks
    the reply complete. `on_start` is called when the first audio of a reply plays, `on_done` once
    all of it has been heard. `pending` is true from the first `say` until then, so a Stop while the
    first sentence is still being synthesized stops it too."""

    LOOKAHEAD = 2

    def __init__(self, tts: TextToSpeech, sink: AudioSink, on_start: Callable[[], None],
                 on_done: Callable[[], None], on_error: Callable[[VoiceError], None] = lambda _e: None,
                 on_play: Callable[[Speech], None] = lambda _speech: None) -> None:
        self._tts = tts
        self._on_play = on_play  # each sentence as it starts playing (the Live bar's loudness)
        self._sink = sink
        self._on_start = on_start
        self._on_done = on_done
        self._on_error = on_error
        self._texts: asyncio.Queue[tuple[str | Speech, bool] | None] = asyncio.Queue()
        self._speech: asyncio.Queue = asyncio.Queue(maxsize=self.LOOKAHEAD)
        self._tasks: list[asyncio.Task] = []
        self._unheard = 0  # sentences said but not yet played
        self.speaking = False
        self.started_at = 0.0

    @property
    def pending(self) -> bool:
        return self.speaking or self._unheard > 0

    def say(self, sentence: str | Speech, *, local_only: bool = False) -> None:
        self._ensure_running()
        self._unheard += 1
        self._texts.put_nowait((sentence, local_only))

    def end(self) -> None:
        """No more sentences in this reply."""
        self._ensure_running()
        self._texts.put_nowait(None)

    async def stop(self) -> None:
        """Silence now, and drop everything queued (barge-in, or the person's Stop)."""
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        self._texts = asyncio.Queue()
        self._speech = asyncio.Queue(maxsize=self.LOOKAHEAD)
        await self._sink.stop()
        self._unheard = 0
        self.speaking = False

    def _ensure_running(self) -> None:
        if not self._tasks:
            loop = asyncio.get_running_loop()
            self._tasks = [loop.create_task(self._synthesize()), loop.create_task(self._play())]

    async def _synthesize(self) -> None:
        while True:  # the end marker (None) passes through to the player
            item = await self._texts.get()
            if item is None:
                await self._speech.put(None)
                continue
            text, local_only = item
            try:
                if isinstance(text, Speech):
                    speech = text
                else:
                    synth = getattr(self._tts, "synthesize_local", self._tts.synthesize) if local_only else self._tts.synthesize
                    speech = await synth(text)
                await self._speech.put(speech)
            except VoiceError as e:  # one sentence that can't be said: say the rest
                self._unheard -= 1
                self._on_error(e)
            except Exception as e:  # noqa: BLE001  an unexpected TTS error must not wedge Speaker
                self._unheard -= 1
                self._on_error(VoiceError("speech", str(e)[:200] or type(e).__name__))

    async def _play(self) -> None:
        loop = asyncio.get_running_loop()
        failed = False  # the output went away: the rest of this reply isn't played, and it says so once
        while True:
            speech = await self._speech.get()
            if speech is None:
                try:
                    await self._sink.drain()
                except VoiceError as e:
                    if not failed:
                        self._on_error(e)
                failed = self.speaking = False
                self._on_done()
                continue
            if failed:
                self._unheard -= 1
                continue
            if not self.speaking:
                self.speaking = True
                self.started_at = loop.time()
                self._on_start()
            self._on_play(speech)
            try:
                await self._sink.play(speech)
            except VoiceError as e:
                failed = True
                self._on_error(e)
            self._unheard -= 1
