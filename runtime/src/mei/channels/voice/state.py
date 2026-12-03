"""Core-side voice session state machine and waiting cues (decisions 0026, 0029, SEC-05, SEC-06).

Encapsulates the pure, subprocess-free state of a voice controller: lifecycle state, capture
generation fencing, screen-lock epochs, active Live/dictation session ownership, unanswered
cancel accounting, and the thinking-cue timer (`Waiting`).
"""

import asyncio
from collections.abc import Callable
from typing import Literal

from mei.protocol import Attachment

from . import wire

States = ("off", "unavailable", "starting", "idle", "listening", "thinking", "speaking", "suspended", "paused")
# How a conversation started, and so when it ends (decision 0026): "button", when closed; "quiet"
# (the shortcut, "Hey Mei"), after QUIET_S with nothing said; "dictate", when the mic is pressed again.
Session = Literal["button", "quiet", "dictate"]
QUIET_S = 30.0
# What a listening sends while it hears: dropped once it has been stopped.
HEARD = (wire.Listening, wire.SpeechStarted, wire.Partial, wire.Final, wire.NoSpeech)

TONE_AFTER_S = 1.0
CHECK_INS = (
    (10.0, "Still on it."),
    (100.0, "This is taking a while. I'm still working on it."),
    (1000.0, "Still working on it. This one is long."),
)


class Waiting:
    """Plays a soft tone and periodic spoken check-ins while Mei thinks on a spoken request."""

    def __init__(self, cue: Callable[[str], object], tone_after_s: float = TONE_AFTER_S,
                 check_ins: tuple[tuple[float, str], ...] = CHECK_INS) -> None:
        """`cue(text)` plays the tone ("") or says `text`, outside any reply."""
        self._cue = cue
        self._tone_after_s = tone_after_s
        self._check_ins = check_ins
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        self.stop()
        self._task = asyncio.ensure_future(self._run())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        began = loop.time()
        await asyncio.sleep(self._tone_after_s)
        self._cue("")
        for at, text in self._check_ins:
            await asyncio.sleep(max(0.0, began + at - loop.time()))
            self._cue(text)


class VoiceSessionState:
    """Cohesive state and capture-fencing machine for `VoiceController` (SEC-05, SEC-06)."""

    def __init__(self, *, initially_locked: bool = True) -> None:
        self.state: str = "off"
        self.note: str = ""
        self.cloud_note: str = ""
        self.conversation: str | None = None
        self.last_spoken_at: float = 0.0
        self.session: Session | None = None
        self.session_owner: str | None = None
        self.speech_heard: bool = False
        self.unanswered_cancels: int = 0
        self.dictating: bool = False
        self.attachment: Attachment | None = None
        self.locked: bool = initially_locked
        self.lock_epoch: int = 0
        self.awaiting_suspend: bool = False
        self.awaiting_reload: bool = False
        self.stopping: bool = False
        self.reading: str | None = None
        self.capture_gen: int = 0

    def bump_capture_gen(self) -> int:
        """Advance the monotonic capture generation to invalidate in-flight STT work (SEC-05)."""
        self.capture_gen += 1
        return self.capture_gen

    def capture_allowed(self, capture_gen: int) -> bool:
        """True only while `capture_gen` is current and capture is not stopped, locked, reloaded, or cancelled."""
        return (
            not self.stopping
            and not self.awaiting_reload
            and capture_gen == self.capture_gen
            and not self.locked
            and not self.awaiting_suspend
            and self.unanswered_cancels == 0
        )

    def should_drop_worker_event(self, event: wire.Event) -> bool:
        """True when an inbound worker event belongs to a cancelled, stopped, reloaded, or locked window."""
        mic_event = (
            isinstance(event, (*HEARD, wire.Transcribe))
            or (isinstance(event, wire.Loudness) and event.source == "mic")
        )
        if (self.unanswered_cancels or self.stopping or self.awaiting_reload) and mic_event:
            return True
        return bool(
            (self.locked or self.awaiting_suspend)
            and (mic_event or isinstance(event, (wire.Woke, wire.BargeIn)))
        )

    def apply_lock(self, locked: bool, *, has_worker: bool) -> int:
        """Synchronously advance the screen-lock epoch and gate capture (SEC-06)."""
        self.lock_epoch += 1
        self.locked = locked
        if locked:
            self.speech_heard = False
            self.awaiting_suspend = has_worker
            self.bump_capture_gen()
        else:
            self.awaiting_suspend = False
        return self.lock_epoch

    def clear_session(self) -> str | None:
        """Reset active Live/dictation session fields; returns any active `reading` message id cleared."""
        self.session = None
        self.session_owner = None
        self.dictating = False
        self.speech_heard = False
        self.attachment = None
        read_id, self.reading = self.reading, None
        return read_id

    def begin_hush(self) -> tuple[bool, str, bool]:
        """Synchronously fence capture for `hush()` before any await; returns `(talking, prev_state, should_cancel)`."""
        talking = self.session is not None or self.dictating
        prev_state = self.state
        should_cancel = talking or prev_state == "listening"
        self.bump_capture_gen()
        if should_cancel:
            self.unanswered_cancels += 1
        self.session = None
        self.session_owner = None
        self.dictating = False
        self.attachment = None
        return talking, prev_state, should_cancel

    def ack_cancel(self) -> None:
        self.unanswered_cancels = max(0, self.unanswered_cancels - 1)

    def on_worker_ready(self) -> None:
        self.unanswered_cancels = 0
        self.awaiting_suspend = False
        self.awaiting_reload = False

    def transition(self, state: str, note: str | None = None) -> tuple[bool, bool]:
        """Apply a `(state, note)` update; returns `(changed, state_changed)`."""
        if note is not None:
            self.note = note
        if state == self.state and note is None:
            return False, False
        state_changed = state != self.state
        self.state = state
        return True, state_changed
