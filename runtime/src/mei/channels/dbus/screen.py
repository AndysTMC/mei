"""Whether the screen is locked, from GNOME's ScreenSaver interface (the Shell implements it): voice
closes the microphone while it is (§11.2)."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence

from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus

from mei.domain.ports import ScreenLockTarget
from mei.ops.runtime import spawn

log = logging.getLogger("mei.system")
SCREENSAVER = "org.gnome.ScreenSaver"
CALL_TIMEOUT_S = 5.0


async def fanout_lock(
    targets: Sequence[ScreenLockTarget],
    locked: bool,
) -> None:
    """Apply every controller's synchronous lock gate immediately, then await async worker I/O
    concurrently so slow worker drains in one controller never leave another unlocked (SEC-06)."""
    coros: list[Awaitable[None]] = []
    for target in targets:
        epoch = target.apply_lock(locked)
        coros.append(target.set_locked(locked, _epoch=epoch))
    results = await asyncio.gather(*coros, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            log.warning("handling the screen lock failed: %s", result)


async def watch_lock(bus: MessageBus, changed: Callable[[bool], Awaitable[None]]) -> Callable[[], None]:
    """Call `changed(locked)` now and whenever the screen locks or unlocks. Returns a stop callback.

    Tracks the current unique owner of `org.gnome.ScreenSaver`, rejects signals from any other
    sender or object path, and fails closed (treats the screen as locked) while the service is
    unavailable, its owner is changing, or its state cannot be queried (SEC-06).

    Lock state transitions are never queued behind a prior slow worker Resume/Suspend drain: each
    newer authoritative transition dispatches immediately so fail-closed gates take effect at once.
    """
    owner: str | None = None
    epoch = 0
    last_delivered: bool | None = None
    initial_settled = asyncio.Event()

    async def deliver(locked: bool, expected_epoch: int) -> None:
        nonlocal last_delivered
        if expected_epoch != epoch:
            return  # superseded by a newer owner change or lock signal
        if last_delivered is locked:
            initial_settled.set()
            return
        last_delivered = locked
        try:
            await changed(locked)
        except Exception as e:  # noqa: BLE001  don't drop later lock transitions
            log.warning("handling the screen lock failed: %s", e)
        finally:
            initial_settled.set()

    async def refresh(target_owner: str, expected_epoch: int) -> None:
        try:
            reply = await asyncio.wait_for(bus.call(Message(
                destination=target_owner, path="/org/gnome/ScreenSaver",
                interface=SCREENSAVER, member="GetActive")), CALL_TIMEOUT_S)
        except TimeoutError:
            log.warning("timed out querying screen lock state; treating screen as locked")
            await deliver(True, expected_epoch)
            return
        if expected_epoch != epoch or owner != target_owner:
            return  # out-of-order reply from a superseded owner or older state
        if reply.message_type == MessageType.METHOD_RETURN and len(reply.body) == 1 and isinstance(reply.body[0], bool):
            await deliver(reply.body[0], expected_epoch)
        else:
            log.warning("couldn't query screen lock state (%s); treating screen as locked", reply.error_name)
            await deliver(True, expected_epoch)

    async def on_owner_changed(target_owner: str | None, expected_epoch: int) -> None:
        if target_owner is None:
            log.info("ScreenSaver owner vanished; treating screen as locked")
        # Immediately invalidate any known-unlocked state before querying the replacement owner.
        await deliver(True, expected_epoch)
        if target_owner is not None:
            await refresh(target_owner, expected_epoch)

    def on_message(msg: Message) -> None:
        nonlocal owner, epoch
        if msg.message_type != MessageType.SIGNAL:
            return
        if (msg.interface == "org.freedesktop.DBus" and msg.member == "NameOwnerChanged"
                and msg.sender == "org.freedesktop.DBus" and len(msg.body) == 3 and msg.body[0] == SCREENSAVER):
            new_owner = msg.body[2] if isinstance(msg.body[2], str) else ""
            owner = new_owner or None
            epoch += 1
            spawn(on_owner_changed(owner, epoch))
            return
        if (msg.interface == SCREENSAVER and msg.member == "ActiveChanged"
                and msg.path == "/org/gnome/ScreenSaver" and owner is not None and msg.sender == owner
                and len(msg.body) == 1 and isinstance(msg.body[0], bool)):
            epoch += 1
            spawn(deliver(msg.body[0], epoch))

    bus.add_message_handler(on_message)
    await asyncio.wait_for(bus.call(Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                           interface="org.freedesktop.DBus", member="AddMatch", signature="s",
                           body=[f"type='signal',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='{SCREENSAVER}'"])),
                           CALL_TIMEOUT_S)
    await asyncio.wait_for(bus.call(Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                           interface="org.freedesktop.DBus", member="AddMatch", signature="s",
                           body=[f"type='signal',interface='{SCREENSAVER}',member='ActiveChanged',path='/org/gnome/ScreenSaver'"])),
                           CALL_TIMEOUT_S)
    epoch += 1
    init_epoch = epoch
    try:
        owner_reply = await asyncio.wait_for(bus.call(Message(
            destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus", member="GetNameOwner", signature="s",
            body=[SCREENSAVER])), CALL_TIMEOUT_S)
    except TimeoutError:
        log.warning("timed out looking up ScreenSaver owner; treating screen as locked")
        await deliver(True, init_epoch)
        return lambda: bus.remove_message_handler(on_message)
    if init_epoch != epoch:
        # NameOwnerChanged arrived mid-startup: wait for the fail-closed lock delivery before returning.
        try:
            await asyncio.wait_for(initial_settled.wait(), CALL_TIMEOUT_S)
        except TimeoutError:
            log.warning("timed out settling initial screen lock state; keeping screen locked")
        return lambda: bus.remove_message_handler(on_message)
    if owner_reply.message_type == MessageType.METHOD_RETURN and owner_reply.body and isinstance(owner_reply.body[0], str):
        owner = owner_reply.body[0]
        await refresh(owner, init_epoch)
        if last_delivered is None:
            try:
                await asyncio.wait_for(initial_settled.wait(), CALL_TIMEOUT_S)
            except TimeoutError:
                log.warning("timed out settling initial screen lock state; keeping screen locked")
    else:
        log.info("ScreenSaver isn't owned (%s); treating screen as locked until available", owner_reply.error_name)
        await deliver(True, init_epoch)
    return lambda: bus.remove_message_handler(on_message)
