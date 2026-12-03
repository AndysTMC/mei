"""Voice conversation, dictation, read-aloud, and model/device management D-Bus handlers."""

from mei.channels.dbus.ports import VoiceService
from mei.protocol import (
    ProtocolError,
    VoiceAttachArgs,
    VoiceDownloadArgs,
    VoiceListenArgs,
    VoiceReadAloudArgs,
    decode_args,
)

from .base import AuthTier, Route, ServiceContext


def routes(ctx: ServiceContext) -> dict[str, Route]:
    def voice_required() -> VoiceService:
        if ctx.voice is None:
            raise ProtocolError("Unavailable", "voice isn't installed")
        return ctx.voice

    async def voice_listen(sender: str, data: str) -> dict:
        args = decode_args(data, VoiceListenArgs)
        voice = voice_required()
        await voice.listen(args.conversation_id, dictate=args.dictate, by=args.by, owner=sender)
        return {"state": voice.state}

    async def voice_stop(_sender: str, _data: str) -> dict:
        if ctx.voice is not None:
            await ctx.voice.hush()
        return {}

    def voice_status(_sender: str, _data: str) -> dict:
        if ctx.voice is None:
            return {
                "state": "unavailable",
                "note": "voice isn't installed",
                "dictating": False,
                "reading_message_id": None,
            }
        return {
            "state": ctx.voice.state,
            "note": ctx.voice.note,
            "dictating": ctx.voice.dictating,
            "reading_message_id": ctx.voice.reading,
        }

    # Setup and Settings (not only the Shell): none of these hands anyone audio. The microphone check
    # returns a level in dB; downloads come from pinned URLs.

    async def voice_models(_sender: str, _data: str) -> dict:
        return await voice_required().models_async()

    def voice_download(_sender: str, data: str) -> dict:
        args = decode_args(data, VoiceDownloadArgs)
        voice_required().download(args.models)
        return {}

    async def voice_check_mic(_sender: str, _data: str) -> dict:
        return await voice_required().check_mic()

    async def voice_fix_mic(_sender: str, _data: str) -> dict:
        return await voice_required().fix_mic()

    async def voice_test_speaker(_sender: str, _data: str) -> dict:
        await voice_required().test_speaker()
        return {}

    async def voice_devices(_sender: str, _data: str) -> dict:
        return await voice_required().devices()

    async def voice_remove(_sender: str, data: str) -> dict:
        await voice_required().remove(decode_args(data, VoiceDownloadArgs).models)
        return {}

    def voice_attach(_sender: str, data: str) -> dict:
        """What was dropped on Mei during a conversation: it goes with the next thing said."""
        args = decode_args(data, VoiceAttachArgs)
        voice_required().attach(args.attachment)
        return {}

    async def voice_read_aloud(_sender: str, data: str) -> dict:
        """A reply's speaker icon: Mei reads it out (VoiceStop stops it)."""
        args = decode_args(data, VoiceReadAloudArgs)
        await voice_required().read_aloud(args.message_id, args.text)
        return {}

    async def voice_stop_reading(_sender: str, _data: str) -> dict:
        if ctx.voice is not None:
            await ctx.voice.stop_reading()
        return {}

    return {
        "VoiceListen": Route(voice_listen, AuthTier.SHELL_ONLY, reason="listen"),
        "VoiceStop": Route(voice_stop, AuthTier.SHELL_ONLY, reason="stop voice"),
        "VoiceStatus": Route(voice_status, AuthTier.PUBLIC),
        "VoiceModels": Route(voice_models, AuthTier.PUBLIC),
        "VoiceDownload": Route(voice_download, AuthTier.PUBLIC),
        "VoiceCheckMic": Route(voice_check_mic, AuthTier.PUBLIC),
        "VoiceFixMic": Route(voice_fix_mic, AuthTier.PUBLIC),
        "VoiceTestSpeaker": Route(voice_test_speaker, AuthTier.PUBLIC),
        "VoiceDevices": Route(voice_devices, AuthTier.PUBLIC),
        "VoiceRemove": Route(voice_remove, AuthTier.PUBLIC),
        "VoiceAttach": Route(voice_attach, AuthTier.SHELL_ONLY, reason="attach files to what's said"),
        "VoiceReadAloud": Route(voice_read_aloud, AuthTier.SHELL_ONLY, reason="read aloud"),
        "VoiceStopReading": Route(voice_stop_reading, AuthTier.SHELL_ONLY, reason="stop reading aloud"),
    }
