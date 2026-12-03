"""Desktop notifications from the runtime itself, for when no Shell is attached (§18.4).

While the Shell extension is attached it notifies, since it knows whether the popup already shows
the conversation. When it isn't (disabled, or Mei running without GNOME Shell's extension), a task
that finishes or needs the person would otherwise go unseen. Notifications use generic prompts
without conversation titles or message content: they can show on the lock screen.
"""

import asyncio
import logging

from mei.tools.base import Notifier
from mei.protocol import Envelope

log = logging.getLogger("mei.ipc")
_FINISHED = {"COMPLETED": "Mei finished", "FAILED": "Mei couldn't finish", "BLOCKED": "Mei got stuck"}
_BODY = {
    "task.finished": "Open Mei to see the reply.",
    "approval.requested": "Open Mei to review the request.",
    "input.requested": "Open Mei to answer.",
}


class Notices:
    def __init__(self, notifier: Notifier | None) -> None:
        self._notifier = notifier
        self._pending: set[asyncio.Task] = set()

    def on_events(self, events: list[Envelope], *, shell_attached: bool) -> None:
        if shell_attached or self._notifier is None:
            return
        for event in events:
            heading = None
            if event.type == "task.finished":
                heading = _FINISHED.get(event.payload.get("state", ""))
            elif event.type == "approval.requested":
                heading = "Mei needs your OK"
            elif event.type == "input.requested":
                heading = "Mei has a question"
            if heading and event.conversation_id:
                # Never echo message-derived titles to system notifications (they can show on the lock screen).
                self._send(heading, _BODY.get(event.type, "Open Mei."))

    def _send(self, title: str, body: str) -> None:
        notifier = self._notifier
        if notifier is None:
            return

        async def send() -> None:
            try:
                await notifier.notify(title, body)
            except Exception as e:  # noqa: BLE001  the task's state is stored either way; only the nudge is lost
                log.warning("couldn't show the notification %r: %s", title, e)

        task = asyncio.get_running_loop().create_task(send())
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
