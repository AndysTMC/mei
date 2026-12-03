"""What a capability is (architecture §9.1).

A capability declares its effects as independent attributes computed from its parameters and the
observed world, never from what the model says it does; the policy engine decides from those. It
runs against an `Env` of ports, so tests give it a fake world and the runtime gives it the desktop.

Domain value types and port protocols live in `mei.domain` (zero-dependency leaf) and are
re-exported here for convenience.
"""

import os
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import ClassVar

import msgspec

from mei.domain.ports import (App, BridgePort, DesktopPort, GSettingsPort, Launcher, MediaPort, MemoryPort, Mount,
                              Notifier, Player, Runner, RunResult, RunSpec, StatusPort, TextExtractor, Volume, Window)
from mei.domain.states import Disposition
from mei.domain.types import (AVAILABLE, CONTENT_CLASSES, LOCAL_UNDOABLE, READ_ONLY, WORKSPACE, ActionResult,
                              Availability, CapabilityError, CheckResult, DataClass, Effects, ErrorClass, Resource)
from mei.ops.runtime import workspaces_dir
from mei.guardrails.path_rules import PathRules

__all__ = [
    "AVAILABLE", "CONTENT_CLASSES", "LOCAL_UNDOABLE", "READ_ONLY", "WORKSPACE", "ActionContext", "ActionResult", "App",
    "Availability", "BridgePort", "Capability", "CapabilityError", "CheckResult", "DataClass",
    "DesktopPort", "Effects", "Env", "ErrorClass", "GSettingsPort", "Launcher", "MediaPort", "MemoryPort", "Mount",
    "Notifier", "Player", "Resource", "RunResult", "RunSpec", "Runner", "StatusPort", "TextExtractor",
    "Volume", "Window", "backups_dir",
]


@dataclass
class Env:
    home: Path
    data_dir: Path  # Mei's own store: backups of overwritten files go under it
    data_home: Path | None = None  # $XDG_DATA_HOME; the trash lives there
    user_dirs: dict[str, Path] = field(default_factory=dict)  # "DOWNLOAD" → ~/Downloads (xdg-user-dirs)
    gsettings: GSettingsPort | None = None
    bridge: Callable[[], BridgePort | None] = lambda: None
    apps: Callable[[], list[App]] = lambda: []
    launcher: Launcher | None = None
    notifier: Notifier | None = None
    extractor: TextExtractor | None = None
    volume: Volume | None = None
    memory: MemoryPort | None = None
    runner: Runner | None = None
    media: MediaPort | None = None
    status: StatusPort | None = None
    cache_home: Path | None = None  # $XDG_CACHE_HOME: task workspaces live under it
    desktop: DesktopPort | None = None  # computer use; None where it can't run
    clock: Callable[[], float] = time.time

    @cached_property
    def rules(self) -> PathRules:
        return PathRules(self.home, self.user_dirs, [self.data_dir])

    @property
    def trash_dir(self) -> Path:
        return (self.data_home or self.home / ".local/share") / "Trash"

    def workspace(self, conversation_id: str) -> Path:
        """A conversation's scratch folder for commands: Mei's own, so changes there need no card."""
        return workspaces_dir(self.cache_home or self.home / ".cache") / conversation_id

    def artifacts(self, conversation_id: str) -> Path:
        """Where a conversation's large outputs are kept; deleted with the conversation."""
        return self.data_dir / "artifacts" / conversation_id

    def path(self, value: str) -> Path:
        """A model-given path, made absolute: `~` is home, and relative paths start at home."""
        if "\0" in value:
            raise ValueError("path cannot contain a NUL byte")
        text = value.strip()
        if not text:
            raise ValueError("path is empty")
        if text == "~" or text.startswith("~/"):
            text = str(self.home) + text[1:]
        elif text.startswith("~"):  # `~otheruser`: not ours to guess at
            raise ValueError(f"unsupported path {value!r}")
        p = Path(text)
        if not p.is_absolute():
            p = self.home / p
        return Path(os.path.normpath(p))

    def show(self, path: Path | str) -> str:
        """A path as people read it: `~/Downloads/x.pdf`."""
        text = str(path)
        home = str(self.home)
        return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


@dataclass
class ActionContext:
    env: Env
    action_id: str
    conversation_id: str = "none"
    task_id: str = ""
    # Each path resource's role → where policy judged it really leads (in order: a command can name several
    # folders), as re-checked just before the run. File capabilities act on exactly these (fs_at.py); empty
    # when a capability runs outside the loop.
    judged: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def backup_dir(self) -> Path:
        """Copies of what this action overwrote. Kept per conversation, and deleted with it."""
        return backups_dir(self.env, self.conversation_id) / self.action_id


def backups_dir(env: Env, conversation_id: str) -> Path:
    return env.data_dir / "backups" / conversation_id


class Capability(ABC):
    name: ClassVar[str]  # "fs.move"
    version: ClassVar[int] = 1
    summary: ClassVar[str]  # model-facing, one or two sentences
    Params: ClassVar[type[msgspec.Struct]]
    idempotent: ClassVar[bool] = False
    timeout_s: ClassVar[float] = 30.0
    meta: ClassVar[bool] = False  # plan.update, ask_user, task.finish: handled by the loop, not run
    always_ask: ClassVar[bool] = False  # a card every time, whatever the preset or grants (shell.run_host)

    def effects(self, p, env: Env) -> Effects:
        return READ_ONLY

    def resources(self, p, env: Env) -> list[Resource]:
        """What it touches. Raises CapabilityError("invalid") for parameters that name nothing usable."""
        return []

    def reads_content(self, p, env: Env) -> Sequence[Path | str]:
        """What its result will carry the contents of (for disclosure to cloud models, §13.5): paths,
        or the value of a non-path resource ("clipboard")."""
        return []

    def available(self, env: Env) -> Availability:
        return AVAILABLE

    @abstractmethod
    def describe(self, p, env: Env) -> str:
        """What it will do, in words for the approval card."""

    async def run(self, p, ctx: ActionContext) -> ActionResult:
        raise NotImplementedError(f"{self.name} is handled by the loop")

    async def busy(self, p, ctx: ActionContext) -> str:
        """Why it shouldn't run just now, or "" when it may (§10.3: the person is using the pointer it
        would move). The task waits (WAITING_RESOURCE) and asks again; it never runs over the person."""
        return ""

    async def verify(self, p, result: ActionResult, ctx: ActionContext) -> CheckResult | None:
        """Did it do what it says (the postcondition)? None: nothing to check."""
        return None

    async def probe(self, p, ctx: ActionContext) -> Disposition:
        """After a crash mid-run: did the world change? Used only for non-idempotent capabilities."""
        return Disposition.UNKNOWN
