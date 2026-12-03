"""Shared routing and context primitives for D-Bus RPC handlers."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from mei.agent.engine import Engine
from mei.channels.dbus.ports import DesktopService, PdfService, VoiceService
from mei.lifecycle.setup import Setup
from mei.memory.store.db import Store

Handler = Callable[[str, str], dict | Awaitable[dict]]


class AuthTier(StrEnum):
    """Explicit caller-authorization tier visible on every D-Bus route."""

    PUBLIC = "public"            # Any local bus peer (read-only queries, pause/cancel, kill switch, settings)
    SHELL_ONLY = "shell_only"    # Verified GNOME Shell extension process only
    INPUT_GATED = "input_gated"  # Shell by default, or external peers when `clients.external_input` is enabled
    CONDITIONAL = "conditional"  # Authorization depends on payload (e.g. turning on external_input, promoting memory)


@dataclass(frozen=True)
class Route:
    handler: Handler
    auth: AuthTier
    reason: str = ""  # human-readable denial reason used by AuthMiddleware for SHELL_ONLY routes


@dataclass
class Client:
    scope: str
    kind: str = ""


class ServiceContext(Protocol):
    """Internal runtime surface passed to D-Bus RPC handler modules."""

    engine: Engine
    store: Store
    clients: dict[str, Client]
    kinds: dict[str, str]
    voice: VoiceService | None
    desktop: DesktopService | None
    pdf: PdfService | None
    setup: Setup | None
    list_models: Callable[[str, str], Awaitable[dict]] | None
    test_provider: Callable[[str], Awaitable[dict]] | None

    async def is_shell(self, sender: str) -> bool: ...
    async def require_shell(self, sender: str, what: str) -> None: ...
    async def require_input_allowed(self, sender: str) -> None: ...
    async def attach_bridge(self, sender: str, path: str) -> None: ...
    def on_client_detached(self, sender: str) -> None: ...
    def streams(self, scope: str) -> list[dict]: ...
