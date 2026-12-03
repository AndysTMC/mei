"""Computer-use status/kill-switch and popup large-page viewer (pictures, PDF) D-Bus handlers."""

import contextlib
import os
from collections.abc import Awaitable, Callable

from mei.tools.computer import jail as computer_jail
from mei.tools.computer.controller import DesktopError
from mei.channels.dbus.ports import PdfService
from mei.protocol import FileArgs, KillSwitchArgs, LatestPictureArgs, PdfPageArgs, ProtocolError, decode_args
from mei.tools.os.png import png_size
from mei.tools.os.run import ToolFailed

from .base import AuthTier, Route, ServiceContext

A11Y_KEY = ("org.gnome.desktop.interface", "toolkit-accessibility")


def _absolute(path: str) -> str:
    """As the Shell gives paths: absolute and normalized, no NUL."""
    if "\0" in path or not os.path.isabs(path) or os.path.normpath(path) != path:
        raise ProtocolError("InvalidArgument", "path must be absolute and normalized")
    return path


async def _file_tool[T](run: Callable[[], Awaitable[T]]) -> T:
    try:
        return await run()
    except FileNotFoundError as e:
        raise ProtocolError("NotFound", str(e)) from None
    except ToolFailed as e:
        raise ProtocolError("InvalidArgument", f"Mei couldn't read this PDF: {e}") from None


def routes(ctx: ServiceContext) -> dict[str, Route]:
    def pdf_required() -> PdfService:
        if ctx.pdf is None:
            raise ProtocolError("Unsupported", "showing PDFs needs pdftoppm and pdfinfo (poppler-utils)")
        return ctx.pdf

    async def kill_switch(_sender: str, data: str) -> dict:
        """Computer use's kill switch (§10.3). No caller check and nothing awaited before killing the worker."""
        args = decode_args(data, KillSwitchArgs)
        if ctx.desktop is not None:
            await ctx.desktop.kill(args.reason or "the kill switch")
        return {"stopped": ctx.engine.stop_computer_use()}

    async def computer_status(_sender: str, _data: str) -> dict:
        """For setup and Settings: can computer use run here, is accessibility on, was the screen allowed?"""
        if ctx.desktop is None:
            return {
                "available": False,
                "reason": computer_jail.missing() or "the session bus isn't reachable",
                "accessibility": False,
                "screen": False,
            }
        accessibility = False
        if ctx.engine.env.gsettings is not None:
            with contextlib.suppress(Exception):
                accessibility = (await ctx.engine.env.gsettings.get(*A11Y_KEY)).strip() == "true"
        return {
            "available": True,
            "reason": "",
            "accessibility": accessibility,
            "screen": await ctx.desktop.screen_allowed(),
        }

    async def computer_allow_screen(_sender: str, _data: str) -> dict:
        """Setup's one consent: GNOME's own dialog asks the person, so any caller may start it."""
        if ctx.desktop is None:
            raise ProtocolError("Unavailable", "computer use isn't available here")
        try:
            await ctx.desktop.allow_screen()
        except DesktopError as e:
            return {"ok": False, "error": e.message}
        return {"ok": True, "error": ""}

    def latest_picture(_sender: str, data: str) -> dict:
        """Where the newest picture of the screen is, for the work page: only the Shell is told."""
        args = decode_args(data, LatestPictureArgs)
        return {"picture": ctx.engine.latest_picture(args.conversation_id, args.task_id)}

    async def pdf_info(_sender: str, data: str) -> dict:
        args = decode_args(data, FileArgs)
        pdf = pdf_required()
        return {"pages": await _file_tool(lambda: pdf.pages(_absolute(args.path)))}

    async def pdf_page(_sender: str, data: str) -> dict:
        """One page drawn as a PNG in the runtime dir (gone at logout), and its size in pixels."""
        args = decode_args(data, PdfPageArgs)
        pdf = pdf_required()
        path = await _file_tool(lambda: pdf.page(_absolute(args.path), args.page, args.width))
        width, height = png_size(path) or (0, 0)
        return {"path": str(path), "width": width, "height": height}

    return {
        "KillSwitch": Route(kill_switch, AuthTier.PUBLIC),
        "ComputerStatus": Route(computer_status, AuthTier.PUBLIC),
        "ComputerAllowScreen": Route(computer_allow_screen, AuthTier.PUBLIC),
        "LatestPicture": Route(latest_picture, AuthTier.SHELL_ONLY, reason="see what Mei saw on the screen"),
        "PdfInfo": Route(pdf_info, AuthTier.SHELL_ONLY, reason="show files"),
        "PdfPage": Route(pdf_page, AuthTier.SHELL_ONLY, reason="show files"),
    }
