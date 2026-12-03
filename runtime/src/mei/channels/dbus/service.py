"""The runtime's D-Bus surface: `com.andystmc.Mei1` (architecture §12, ADR 0003).

Handlers are synchronous whenever possible. In a single-threaded runtime that makes `Attach` atomic:
the client is registered, the snapshot is taken at seq N, and the reply is queued before any later
event can be emitted, so nothing falls between the snapshot and live delivery.
"""

import asyncio
import contextlib
import importlib.metadata
import inspect
import logging
from collections.abc import Awaitable, Callable

from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus
from dbus_fast.constants import NameFlag, RequestNameReply

from mei import protocol
from mei.agent.base import EventPublisher
from mei.agent.engine import Engine
from mei.channels.dbus.auth import AuthMiddleware, DbusAuthenticator
from mei.lifecycle.setup import Setup
from mei.ops.runtime import spawn
from mei.protocol import Envelope, ProtocolError, encode
from mei.tools.base import Notifier

from .bridge import ShellBridgeClient
from .handlers import chat, computer, config, memory
from .handlers import voice as voice_handlers
from .handlers.base import Client, Handler, Route
from .notices import Notices
from .peers import shell_check
from .ports import DesktopService, PdfService, VoiceService

log = logging.getLogger("mei.ipc")
try:
    RUNTIME_VERSION = importlib.metadata.version("mei-runtime")
except importlib.metadata.PackageNotFoundError:
    RUNTIME_VERSION = "0.1.0"


class NameTaken(RuntimeError):
    pass


class RuntimeService(EventPublisher):
    """D-Bus server lifecycle, signal broadcast, auth gates, and route dispatch."""

    def __init__(
        self,
        bus: MessageBus,
        engine: Engine,
        list_models: Callable[[str, str], Awaitable[dict]] | None = None,
        setup: Setup | None = None,
        test_provider: Callable[[str], Awaitable[dict]] | None = None,
        is_shell: Callable[[str], Awaitable[bool]] | None = None,
        notifier: Notifier | None = None,
        voice: VoiceService | None = None,
        desktop: DesktopService | None = None,
        pdf: PdfService | None = None,
    ) -> None:
        self._bus = bus
        self.engine = engine
        self._is_shell = is_shell or shell_check(bus)
        self._auth = DbusAuthenticator(engine.store, self._is_shell)
        self._middleware = AuthMiddleware(self._auth)
        self.bridge: ShellBridgeClient | None = None
        self._notices = Notices(notifier)
        self.list_models = list_models
        self.setup = setup
        self.test_provider = test_provider
        self.voice: VoiceService | None = voice
        self.desktop: DesktopService | None = desktop
        self.pdf: PdfService | None = pdf
        self.store = engine.store
        self.clients: dict[str, Client] = {}
        self.kinds: dict[str, str] = {}
        self._rpc_tasks: set[asyncio.Task] = set()
        self._started = False

        self.routes: dict[str, Route] = {}
        self._methods: dict[str, Handler] = {}
        for name, route in {
            **chat.routes(self, RUNTIME_VERSION),
            **config.routes(self),
            **memory.routes(self),
            **voice_handlers.routes(self),
            **computer.routes(self),
        }.items():
            self.register_route(name, route)

    def register_route(self, name: str, route: Route) -> None:
        """Register `route` under `name`, wrapping it with `AuthMiddleware` for tier enforcement (SEC-08)."""
        self.routes[name] = route
        self._methods[name] = self._middleware.wrap(name, route)

    async def start(self) -> None:
        self._bus.add_message_handler(self._on_message)
        self._started = True
        await self._bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=["type='signal',sender='org.freedesktop.DBus',member='NameOwnerChanged'"],
            )
        )
        reply = await self._bus.request_name(protocol.BUS_NAME, NameFlag.DO_NOT_QUEUE)
        if reply not in (RequestNameReply.PRIMARY_OWNER, RequestNameReply.ALREADY_OWNER):
            raise NameTaken(f"{protocol.BUS_NAME} is owned by another process")
        log.info("serving %s as %s", protocol.BUS_NAME, self._bus.unique_name)

    async def close(self, timeout: float = 3.0) -> None:
        """Stop dispatching new D-Bus calls and drain any in-flight async RPC tasks."""
        if self._started:
            self._started = False
            with contextlib.suppress(Exception):
                self._bus.remove_message_handler(self._on_message)
        pending = [t for t in list(self._rpc_tasks) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    await asyncio.gather(*pending, return_exceptions=True)

    # ── Publisher (used by the engine) ──────────────────────────────────────

    def publish(self, events: list[Envelope]) -> None:
        for event in events:
            self._send(event)
        # The verified bridge, not a client's own claim to be the Shell: a program pretending to be
        # it must not be able to silence these.
        self._notices.on_events(events, shell_attached=self.bridge is not None and self.bridge.name in self.clients)

    def publish_ephemeral(self, event: Envelope) -> None:
        self._send(event)

    def _send(self, event: Envelope) -> None:
        body = encode(event)
        for name, client in self.clients.items():
            if client.scope == "all" or event.conversation_id in (None, client.scope):
                self._bus.send(
                    Message(
                        message_type=MessageType.SIGNAL,
                        destination=name,
                        path=protocol.OBJECT_PATH,
                        interface=protocol.INTERFACE,
                        member="Event",
                        signature="s",
                        body=[body],
                    )
                )

    # ── ServiceContext helpers (used by mei.channels.dbus.handlers.*) ───────

    async def is_shell(self, sender: str) -> bool:
        return await self._auth.is_shell(sender)

    async def require_shell(self, sender: str, what: str) -> None:
        await self._auth.require_shell(sender, what)

    async def require_input_allowed(self, sender: str) -> None:
        """New requests (and resuming one) act with the person's authority: Shell only, unless the
        person let other programs in (§13.7)."""
        await self._auth.require_input_allowed(sender)

    async def attach_bridge(self, sender: str, path: str) -> None:
        """Only the Shell's own bridge is used: another program offering one could feed Mei false
        window lists or launch things in the Shell's name."""
        if not path.startswith("/") or not await self._is_shell(sender):
            log.warning("ignored a Shell bridge offered by %s", sender)
            return
        if sender not in self.kinds:
            return  # the Shell left while we were verifying its identity
        self.bridge = ShellBridgeClient(self._bus, sender, path)
        log.info("the Shell bridge is attached")

    def on_client_detached(self, sender: str) -> None:
        """Stop button/dictation voice capture if its owning Shell client detached or disappeared (VOI-102)."""
        if self.voice is not None:
            spawn(self.voice.on_client_detached(sender))

    def streams(self, scope: str) -> list[dict]:
        return [s.view() for s in self.engine.streams.values() if scope in ("all", s.conversation_id)]

    # ── Direct invocation (for in-process tests and fixture generators) ─────

    def call_sync(self, method: str, sender: str, data: str = "{}") -> dict:
        handler = self._methods[method]
        result = handler(sender, data)
        if inspect.isawaitable(result):
            raise TypeError(f"{method} is async; await call() instead")
        return result

    async def call(self, method: str, sender: str, data: str = "{}") -> dict:
        handler = self._methods[method]
        result = handler(sender, data)
        if inspect.isawaitable(result):
            return await result
        return result

    # ── D-Bus Dispatch ──────────────────────────────────────────────────────

    def _on_message(self, msg: Message):
        if msg.message_type == MessageType.SIGNAL:
            if msg.member == "NameOwnerChanged" and msg.sender == "org.freedesktop.DBus":
                name, _old, new = msg.body
                if not new and self.bridge is not None and self.bridge.name == name:
                    self.bridge = None  # the Shell went away: windows, clipboard, and launching go with it
                    log.info("the Shell bridge left")
                if not new:
                    left_client = self.clients.pop(name, None) is not None
                    left_kind = self.kinds.pop(name, None) is not None
                    if left_client or left_kind:
                        self.on_client_detached(name)
                        log.info("client %s left", name)
            return None
        if (
            msg.message_type != MessageType.METHOD_CALL
            or msg.path != protocol.OBJECT_PATH
            or msg.interface != protocol.INTERFACE
        ):
            return None
        handler = self._methods.get(msg.member or "")
        if handler is None:
            return Message.new_error(msg, "org.freedesktop.DBus.Error.UnknownMethod", f"no method {msg.member}")
        if msg.signature != "s":
            return Message.new_error(msg, "org.freedesktop.DBus.Error.InvalidArgs", "expected one JSON string")
        if inspect.iscoroutinefunction(handler):
            task = spawn(self._reply_async(msg, handler))
            self._rpc_tasks.add(task)
            task.add_done_callback(self._rpc_tasks.discard)
            return True
        return self._reply(msg, lambda: handler(msg.sender or "", msg.body[0]))

    def _reply(self, msg: Message, produce: Callable[[], object]) -> Message:
        try:
            return Message.new_method_return(msg, "s", [encode(produce())])
        except ProtocolError as e:
            return Message.new_error(msg, f"{protocol.ERROR_PREFIX}.{e.name}", e.message)
        except Exception:
            log.exception("%s failed", msg.member)
            return Message.new_error(msg, f"{protocol.ERROR_PREFIX}.Internal", "internal error (see the runtime log)")

    async def _reply_async(self, msg: Message, handler: Handler) -> None:
        try:
            res = handler(msg.sender or "", msg.body[0])
            result = await res if inspect.isawaitable(res) else res
            reply = self._reply(msg, lambda: result)
        except ProtocolError as e:
            reply = Message.new_error(msg, f"{protocol.ERROR_PREFIX}.{e.name}", e.message)
        except Exception:
            log.exception("%s failed", msg.member)
            reply = Message.new_error(msg, f"{protocol.ERROR_PREFIX}.Internal", "internal error (see the runtime log)")
        self._bus.send(reply)
