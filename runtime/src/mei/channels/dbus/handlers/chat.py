"""Conversation, task, approval, grant, and connection lifecycle D-Bus handlers."""

import os

import msgspec

from mei import protocol
from mei.domain.constants import JournalLimits
from mei.protocol import (
    AnswerInputArgs,
    AttachArgs,
    ConversationCommandArgs,
    GetConversationArgs,
    HelloArgs,
    ProtocolError,
    ResolveApprovalArgs,
    RevokeGrantArgs,
    SubmitInputArgs,
    TaskCommandArgs,
    decode_args,
)
from mei.memory.store import repo

from .base import AuthTier, Client, Route, ServiceContext

MAX_REPLAY_EVENTS = JournalLimits.MAX_REPLAY_EVENTS


def routes(ctx: ServiceContext, runtime_version: str) -> dict[str, Route]:
    async def hello(sender: str, data: str) -> dict:
        args = decode_args(data, HelloArgs)
        if args.protocol[0] != protocol.PROTOCOL_MAJOR:
            raise ProtocolError("Unsupported", f"runtime speaks protocol {protocol.PROTOCOL_MAJOR}.x")
        ctx.kinds[sender] = args.client.kind
        if args.bridge:
            await ctx.attach_bridge(sender, args.bridge)
        return {
            "epoch": ctx.store.epoch,
            "protocol": [protocol.PROTOCOL_MAJOR, protocol.PROTOCOL_MINOR],
            "runtime_version": runtime_version,
            "seq": ctx.store.last_seq(),
            "pid": os.getpid(),
        }

    def attach(sender: str, data: str) -> dict:
        args = decode_args(data, AttachArgs)
        if args.scope != "all" and repo.get_conversation(ctx.store, args.scope) is None:
            raise ProtocolError("NotFound", "no such conversation")
        ctx.clients[sender] = Client(args.scope, ctx.kinds.get(sender, ""))
        seq = ctx.store.last_seq()
        streams = ctx.streams(args.scope)
        if 0 < args.after_seq <= seq and seq - args.after_seq <= MAX_REPLAY_EVENTS:
            events = repo.events_after(ctx.store, args.after_seq, args.scope)
            return {
                "epoch": ctx.store.epoch,
                "seq": seq,
                "mode": "replay",
                "events": [msgspec.to_builtins(e) for e in events],
                "streams": streams,
            }
        snapshot = (
            {"conversations": repo.list_conversations(ctx.store)}
            if args.scope == "all"
            else repo.conversation_snapshot(ctx.store, args.scope)
        )
        return {"epoch": ctx.store.epoch, "seq": seq, "mode": "snapshot", "snapshot": snapshot, "streams": streams}

    def detach(sender: str, _data: str) -> dict:
        ctx.clients.pop(sender, None)
        ctx.on_client_detached(sender)
        return {}

    def get_conversation(_sender: str, data: str) -> dict:
        args = decode_args(data, GetConversationArgs)
        return {
            "epoch": ctx.store.epoch,
            "seq": ctx.store.last_seq(),
            **repo.conversation_snapshot(ctx.store, args.conversation_id),
            "streams": ctx.streams(args.conversation_id),
        }

    def submit_input(_sender: str, data: str) -> dict:
        args = decode_args(data, SubmitInputArgs)
        return ctx.engine.submit_input(args)

    def cancel(_sender: str, data: str) -> dict:
        return ctx.engine.cancel(decode_args(data, TaskCommandArgs))

    def resume(_sender: str, data: str) -> dict:
        return ctx.engine.resume(decode_args(data, TaskCommandArgs))

    def pause(_sender: str, data: str) -> dict:
        """Like Cancel, anyone may hold a task back; going on (Resume) acts with the person's authority."""
        return ctx.engine.pause(decode_args(data, TaskCommandArgs))

    def delete_conversation(_sender: str, data: str) -> dict:
        return ctx.engine.delete_conversation(decode_args(data, ConversationCommandArgs))

    def resolve_approval(sender: str, data: str) -> dict:
        return ctx.engine.resolve_approval(decode_args(data, ResolveApprovalArgs), decided_by=sender)

    def answer_input(_sender: str, data: str) -> dict:
        return ctx.engine.answer_input(decode_args(data, AnswerInputArgs))

    def list_grants(_sender: str, _data: str) -> dict:
        return ctx.engine.list_grants()

    def revoke_grant(_sender: str, data: str) -> dict:
        return ctx.engine.revoke_grant(decode_args(data, RevokeGrantArgs))

    def ping(_sender: str, _data: str) -> dict:
        # COMPAT: kept for external health probes and CLI readiness checks.
        return {"seq": ctx.store.last_seq()}

    return {
        "Hello": Route(hello, AuthTier.PUBLIC),
        "Attach": Route(attach, AuthTier.PUBLIC),
        "Detach": Route(detach, AuthTier.PUBLIC),
        "GetConversation": Route(get_conversation, AuthTier.PUBLIC),
        "SubmitInput": Route(submit_input, AuthTier.INPUT_GATED),
        "Cancel": Route(cancel, AuthTier.PUBLIC),
        "Resume": Route(resume, AuthTier.INPUT_GATED),
        "Pause": Route(pause, AuthTier.PUBLIC),
        "DeleteConversation": Route(delete_conversation, AuthTier.SHELL_ONLY, reason="delete conversations"),
        "ResolveApproval": Route(resolve_approval, AuthTier.SHELL_ONLY, reason="approve actions"),
        "AnswerInput": Route(answer_input, AuthTier.SHELL_ONLY, reason="answer Mei's questions"),
        "ListGrants": Route(list_grants, AuthTier.PUBLIC),
        "RevokeGrant": Route(revoke_grant, AuthTier.PUBLIC),
        "Ping": Route(ping, AuthTier.PUBLIC),
    }
