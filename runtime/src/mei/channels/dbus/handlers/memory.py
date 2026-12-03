"""Long-term memory D-Bus handlers."""

from mei.protocol import ForgetMemoryArgs, MemoriesArgs, UpdateMemoryArgs, decode_args

from .base import AuthTier, Route, ServiceContext


def routes(ctx: ServiceContext) -> dict[str, Route]:
    def memories(_sender: str, data: str) -> dict:
        return ctx.engine.memories(decode_args(data, MemoriesArgs))

    async def update_memory(sender: str, data: str) -> dict:
        args = decode_args(data, UpdateMemoryArgs)
        return ctx.engine.update_memory(args, from_shell=await ctx.is_shell(sender))

    def forget_memory(_sender: str, data: str) -> dict:
        return ctx.engine.forget_memory(decode_args(data, ForgetMemoryArgs))

    return {
        "Memories": Route(memories, AuthTier.PUBLIC),
        "UpdateMemory": Route(update_memory, AuthTier.CONDITIONAL),
        "ForgetMemory": Route(forget_memory, AuthTier.PUBLIC),
    }
