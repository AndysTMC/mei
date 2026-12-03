"""Port protocols and transfer records connecting capabilities, system adapters, policy, and computer use.

Pure leaf module: zero upward imports into capabilities, system, policy, computer, store, or core.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import msgspec


class PathEnv(Protocol):
    """Minimal path resolution surface needed by policy provenance analysis."""

    home: Path
    user_dirs: dict[str, Path]

    def path(self, value: str) -> Path: ...
    def show(self, path: Path | str) -> str: ...


class GSettingsPort(Protocol):
    async def get(self, schema: str, key: str) -> str: ...  # GVariant text
    async def set(self, schema: str, key: str, value: str) -> None: ...
    async def range(self, schema: str, key: str) -> str: ...


class Window(msgspec.Struct, frozen=True, kw_only=True):
    app_id: str
    title: str
    focused: bool = False
    id: int = 0  # the Shell's window id, for focusing it
    pid: int = 0  # its process: how computer use finds its accessible tree
    # Its buffer rectangle in stage coordinates {x, y, width, height}: where AT-SPI's window-relative
    # extents start (decision 0022). None from a Shell that doesn't give it.
    buffer: dict | None = None


class BridgePort(Protocol):
    """The Shell extension's narrow bridge (§12.6); absent while no Shell is attached."""

    async def list_windows(self) -> list[Window]: ...
    async def launch_app(self, app_id: str, uris: list[str]) -> None: ...
    async def focus_window(self, window_id: int) -> None: ...
    async def clipboard_get(self) -> str: ...
    async def clipboard_set(self, text: str) -> None: ...
    async def idle_ms(self) -> int: ...
    async def monitors(self) -> list[dict]: ...  # [{x, y, width, height, scale}], stage coordinates


class Player(msgspec.Struct, frozen=True, kw_only=True):
    name: str  # its bus name, org.mpris.MediaPlayer2.<name>
    identity: str  # "Rhythmbox"
    status: str = ""  # Playing, Paused, Stopped
    title: str = ""
    artist: str = ""


class MediaPort(Protocol):
    """Media players on the session bus (MPRIS)."""

    async def players(self) -> list[Player]: ...
    async def control(self, name: str, action: str) -> None: ...


@dataclass
class Seen:
    """A computer-use snapshot as the core keeps it: enough to judge an act before it runs (§10.4)."""

    token: str
    window: dict
    app: str
    nodes: dict[str, dict]
    picture: tuple[int, int] | None = None  # its size, when it has one


class DesktopPort(Protocol):
    """Computer use (`mei/tools/computer/controller.py`): the desktop worker behind its jail."""

    async def observe(self, window: dict, monitors: list, *, picture: bool, max_nodes: int = 250,
                      screen: bool = False) -> dict: ...
    async def act(self, token: str, action: str, *, element: str = "", point: list | None = None, text: str = "",
                  window: dict | None = None, monitors: list | None = None, needs_input: bool = True) -> dict: ...
    def seen(self, token: str) -> Seen | None: ...
    def person_active(self, idle_ms: int) -> bool: ...  # has someone else used the pointer or keys lately?
    @property
    def locked(self) -> bool: ...


class StatusPort(Protocol):
    async def read(self) -> dict: ...


@dataclass(frozen=True)
class App:
    id: str  # the desktop file id, "org.gnome.Nautilus"
    name: str  # "Files"
    generic: str = ""  # "File Manager"
    comment: str = ""
    keywords: tuple[str, ...] = ()
    path: Path = field(default=Path())


class Launcher(Protocol):
    async def launch(self, app: App, uris: list[str]) -> None: ...


class Volume(Protocol):
    async def get(self) -> tuple[int, bool]: ...  # (percent, muted)
    async def set(self, percent: int, muted: bool) -> None: ...


class MemoryPort(Protocol):
    """Mei's memory and history, as the memory tools see them (`mei/memory/store/memory.py` behind it)."""

    def search(self, text: str, limit: int) -> Sequence[Mapping[str, Any]]: ...
    def history(self, text: str, limit: int) -> Sequence[Mapping[str, Any]]: ...
    def get(self, memory_id: str) -> Mapping[str, Any] | None: ...
    def archive(self, memory_id: str) -> Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class Mount:
    path: Path
    writable: bool = False
    fd: int | None = None  # the folder held open (fs_at.folder): bound by fd, so a link swap can't redirect it


@dataclass(frozen=True)
class RunSpec:
    command: str
    cwd: Path
    timeout_s: float
    spill: Path  # where the full output goes
    workspace: Path | None = None  # the conversation's scratch folder, writable; tools' caches go there
    home: Path | None = None  # the person's home: $HOME inside the jail, so ~/Desktop is theirs (if named)
    workspace_fd: int | None = None  # the workspace held open, bound by fd
    cwd_fd: int | None = None  # host commands: the judged folder held open, run there
    mounts: tuple[Mount, ...] = ()
    hidden: tuple[Path, ...] = ()  # sensitive files and folders inside the mounts, masked
    network: bool = False
    sandboxed: bool = True  # False: shell.run_host, the person's own session as it is
    # Would Mei hide this file? Folders with a descriptor are watched while the command runs, and a
    # file this says yes to that appears stops it (`mei/tools/os/watch.py`).
    secret: Callable[[Path], bool] | None = None


@dataclass
class RunResult:
    exit_code: int | None  # None: killed (timeout or cancel)
    head: bytes
    tail: bytes
    total_bytes: int
    seconds: float
    timed_out: bool = False
    spilled: Path | None = None
    notes: list[str] = field(default_factory=list)
    secret_appeared: Path | None = None  # stopped: this appeared in a watched folder; the output is withheld
    watch_incomplete: bool = False  # refused/stopped: secret watch coverage could not cover every directory


class Runner(Protocol):
    """Runs commands in a jail or on the host (`mei.tools.sandbox.runner.Sandbox`)."""

    def available(self, sandboxed: bool = True) -> bool: ...
    async def run(self, spec: RunSpec) -> RunResult: ...


class Notifier(Protocol):
    async def notify(self, title: str, body: str) -> int: ...


class TextExtractor(Protocol):
    async def pdf_text(self, file_fd: int, max_chars: int) -> str:
        """The text of the PDF open at `file_fd` (the file judged, opened without following links)."""
        ...


class SecretStore(ABC):
    """Abstract contract for OS keyring / secret storage (implemented by `KeyringSecretStore`)."""

    @abstractmethod
    async def lookup_provider_key(self, provider_id: str) -> str | None:
        """Return the stored API key for `provider_id`, or None if absent. Raises `SecretStoreError` on failure."""

    @abstractmethod
    async def store_provider_key(self, provider_id: str, value: str) -> None:
        """Persist `value` as the API key for `provider_id`. Raises `SecretStoreError` on failure."""

    @abstractmethod
    async def lookup_secret(self, name: str) -> str | None:
        """Return one of Mei's internal secrets under `name`, or None if absent."""

    @abstractmethod
    async def store_secret(self, name: str, label: str, value: str) -> None:
        """Persist an internal secret `value` under `name` with human-readable `label`."""

    @abstractmethod
    async def delete_all_secrets(self) -> tuple[int, int]:
        """Delete every Mei provider key and secret; returns `(deleted, left)`."""

    @abstractmethod
    async def state(self) -> str:
        """Return `"unlocked"`, `"locked"`, or `"missing"`."""

    @abstractmethod
    async def unlock(self, timeout: float = 120.0) -> str:
        """Request the desktop keyring to unlock and return the resulting state."""


class ScreenLockTarget(ABC):
    """Abstract contract for subsystems that must gate capture/actions when the screen locks (SEC-06)."""

    @abstractmethod
    def apply_lock(self, locked: bool) -> int:
        """Synchronously apply the authoritative lock gate before any async worker I/O; returns lock epoch."""

    @abstractmethod
    async def set_locked(self, locked: bool, *, _epoch: int | None = None) -> None:
        """Apply (if `_epoch` is None) and finish async worker suspension/resumption for this lock epoch."""


class LogRedactor(ABC):
    """Abstract contract for scrubbing sensitive tokens from logs, errors, and diagnostic strings."""

    @abstractmethod
    def redact(self, text: str) -> str:
        """Mask recognized secret patterns (Bearer tokens, API key prefixes, query params) in `text`."""

    @abstractmethod
    def scrub(self, text: str, secrets: Sequence[str]) -> str:
        """Remove exact known `secrets` and then apply pattern redaction."""
