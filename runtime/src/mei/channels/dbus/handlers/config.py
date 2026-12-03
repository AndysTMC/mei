"""Config, provider discovery, setup assistant, and log ring-buffer D-Bus handlers."""

from mei.ops.logging import RECENT
from mei.lifecycle.setup import Setup
from mei.protocol import (
    GetLogsArgs,
    ListModelsArgs,
    ProtocolError,
    SetupApplyArgs,
    TestProviderArgs,
    UpdateConfigArgs,
    decode_args,
)
from mei.models.providers.profiles import PROFILES
from mei.memory.store import repo

from .base import AuthTier, Route, ServiceContext


def routes(ctx: ServiceContext) -> dict[str, Route]:
    def get_config(_sender: str, _data: str) -> dict:
        return ctx.engine.get_config()

    async def update_config(sender: str, data: str) -> dict:
        """Settings may change any setting except enabling external input: only the Shell turns it on (§13.7)."""
        args = decode_args(data, UpdateConfigArgs)
        _revision, current = repo.get_config(ctx.store)
        if args.config.clients.external_input and not current.clients.external_input:
            await ctx.require_shell(sender, "let other programs give Mei requests")
        return ctx.engine.update_config(args)

    def list_providers(_sender: str, _data: str) -> dict:
        return {
            "providers": [
                {
                    "id": p.id,
                    "label": p.label,
                    "type": p.type,
                    "auth": p.auth,
                    "selectable": p.selectable,
                    "unavailable": p.unavailable,
                    "default_url": p.chat_url,
                    "fallback_models": list(p.fallback_models),
                }
                for p in PROFILES.values()
            ]
        }

    async def list_models(_sender: str, data: str) -> dict:
        args = decode_args(data, ListModelsArgs)
        if args.provider not in PROFILES:
            raise ProtocolError("NotFound", f"no provider {args.provider!r}")
        if ctx.list_models is None:
            raise ProtocolError("Unsupported", "model discovery is not available")
        return await ctx.list_models(args.provider, args.url)

    def need_setup() -> Setup:
        if ctx.setup is None:
            raise ProtocolError("Unsupported", "setup is not available")
        return ctx.setup

    async def setup_status(_sender: str, _data: str) -> dict:
        return await need_setup().status()

    async def setup_apply(_sender: str, data: str) -> dict:
        args = decode_args(data, SetupApplyArgs)
        return await need_setup().apply(args.step, args.choices)

    async def test_provider(_sender: str, data: str) -> dict:
        args = decode_args(data, TestProviderArgs)
        if args.provider and args.provider not in PROFILES:
            raise ProtocolError("NotFound", f"no provider {args.provider!r}")
        if ctx.test_provider is None:
            raise ProtocolError("Unsupported", "provider tests are not available")
        return await ctx.test_provider(args.provider)

    def get_logs(_sender: str, data: str) -> dict:
        after = decode_args(data, GetLogsArgs).after
        entries = RECENT.after(after)
        return {"entries": entries, "last": entries[-1]["id"] if entries else min(max(0, after), RECENT.last_id)}

    def clear_logs(_sender: str, _data: str) -> dict:
        RECENT.clear()
        return {}

    return {
        "GetConfig": Route(get_config, AuthTier.PUBLIC),
        "UpdateConfig": Route(update_config, AuthTier.CONDITIONAL),
        "ListProviders": Route(list_providers, AuthTier.PUBLIC),
        "ListModels": Route(list_models, AuthTier.PUBLIC),
        "SetupStatus": Route(setup_status, AuthTier.PUBLIC),
        "SetupApply": Route(setup_apply, AuthTier.PUBLIC),
        "TestProvider": Route(test_provider, AuthTier.PUBLIC),
        "GetLogs": Route(get_logs, AuthTier.PUBLIC),
        "ClearLogs": Route(clear_logs, AuthTier.PUBLIC),
    }
