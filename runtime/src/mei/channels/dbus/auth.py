"""Centralized D-Bus caller authorization middleware enforcing `Route.auth` tiers at dispatch (SEC-08).

`AuthTier.SHELL_ONLY` and `AuthTier.INPUT_GATED` are enforced here on every registered route so a
handler can never accidentally omit its peer check. `AuthTier.CONDITIONAL` routes keep their
payload-dependent checks inside the handler, and `AuthTier.PUBLIC` routes pass straight through.
"""

import inspect
import logging
from collections.abc import Awaitable, Callable

from mei.channels.dbus.handlers.base import AuthTier, Handler, Route
from mei.memory.store import repo
from mei.memory.store.db import Store
from mei.protocol import ProtocolError

log = logging.getLogger("mei.channels.dbus.auth")


class DbusAuthenticator:
    """Caller identity and input-admission checks backed by `peers.shell_check` and `clients.external_input`."""

    def __init__(self, store: Store, is_shell_fn: Callable[[str], Awaitable[bool]]) -> None:
        self._store = store
        self._is_shell = is_shell_fn

    async def is_shell(self, sender: str) -> bool:
        return await self._is_shell(sender)

    async def require_shell(self, sender: str, what: str) -> None:
        if not await self._is_shell(sender):
            log.warning("refused %s from %s: not the Shell", what, sender)
            raise ProtocolError("AccessDenied", f"only Mei in the top bar can {what}")

    async def require_input_allowed(self, sender: str) -> None:
        _revision, current = repo.get_config(self._store)
        if not current.clients.external_input and not await self._is_shell(sender):
            raise ProtocolError(
                "AccessDenied",
                "only Mei in the top bar can give Mei requests; other programs "
                "can be allowed in Mei's settings (clients.external_input)",
            )


class AuthMiddleware:
    """Wraps D-Bus route handlers so `SHELL_ONLY` and `INPUT_GATED` tiers are enforced centrally (SEC-08)."""

    def __init__(self, authenticator: DbusAuthenticator) -> None:
        self._auth = authenticator

    def wrap(self, method_name: str, route: Route) -> Handler:
        """Return a handler enforcing `route.auth` before invoking `route.handler`."""
        tier = route.auth
        inner = route.handler
        if tier == AuthTier.SHELL_ONLY:
            what = route.reason or f"call {method_name}"

            async def shell_only_guard(sender: str, data: str) -> dict:
                await self._auth.require_shell(sender, what)
                res = inner(sender, data)
                return await res if inspect.isawaitable(res) else res

            return shell_only_guard

        if tier == AuthTier.INPUT_GATED:
            async def input_gated_guard(sender: str, data: str) -> dict:
                await self._auth.require_input_allowed(sender)
                res = inner(sender, data)
                return await res if inspect.isawaitable(res) else res

            return input_gated_guard

        return inner


__all__ = ["AuthMiddleware", "DbusAuthenticator"]
