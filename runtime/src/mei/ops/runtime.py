"""Runtime infrastructure primitives: XDG paths, stable writer locks, on-demand resources, and task tracking.

Consolidates low-level runtime plumbing (previously split across `mei.infra.{paths,ondemand,background,need}`)
and provides the sibling `WriterLock` shared by SQLite startup and `uninstall --purge` (OPS-01).
"""

import asyncio
import contextlib
import fcntl
import logging
import os
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

log = logging.getLogger("mei.ops.runtime")


# ── Null-check assertion helper ──────────────────────────────────────────────


def need[T](value: T | None) -> T:
    """Unwrap an invariant-guaranteed value, raising `LookupError` instead of silent `None` propagation."""
    if value is None:
        raise LookupError("required record or port is missing")
    return value


# ── XDG paths & Mei data-directory ownership / locking (OPS-01) ──────────────


class XdgPaths:
    """XDG Base Directory resolver for Mei's store, config, cache, workspaces, and user directories."""

    @staticmethod
    def _xdg(variable: str, default: str) -> Path:
        value = os.environ.get(variable, "")
        return Path(value) if os.path.isabs(value) else Path.home() / default

    @classmethod
    def data_home(cls) -> Path:
        return cls._xdg("XDG_DATA_HOME", ".local/share")

    @classmethod
    def config_home(cls) -> Path:
        return cls._xdg("XDG_CONFIG_HOME", ".config")

    @classmethod
    def cache_home(cls) -> Path:
        return cls._xdg("XDG_CACHE_HOME", ".cache")

    @classmethod
    def workspaces_dir(cls, cache: Path | None = None) -> Path:
        """Command scratch folders, one per conversation, under `$XDG_CACHE_HOME/mei/workspaces`."""
        return (cache or cls.cache_home()) / "mei" / "workspaces"

    @classmethod
    def data_dir(cls) -> Path:
        """Mei's store directory (`MEI_DATA_DIR` overrides for tests and development)."""
        return Path(os.environ["MEI_DATA_DIR"]) if os.environ.get("MEI_DATA_DIR") else cls.data_home() / "mei"

    @classmethod
    def user_dirs(cls, home: Path | None = None) -> dict[str, Path]:
        """Standard user folders from `user-dirs.dirs` (`DOWNLOAD`, `DOCUMENTS`, …)."""
        home = home or Path.home()
        found: dict[str, Path] = {}
        try:
            text = (cls.config_home() / "user-dirs.dirs").read_text(encoding="utf-8")
        except OSError:
            text = ""
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("XDG_") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            value = value.strip().strip('"').replace("$HOME", str(home))
            path = Path(value)
            if name.endswith("_DIR") and path.is_absolute() and path != home and path.is_dir():
                found[name[4:-4]] = path
        if not found:
            for key, name in (("DOWNLOAD", "Downloads"), ("DOCUMENTS", "Documents"), ("PICTURES", "Pictures"),
                              ("MUSIC", "Music"), ("VIDEOS", "Videos"), ("DESKTOP", "Desktop")):
                if (home / name).is_dir():
                    found[key] = home / name
        return found


def data_home() -> Path:
    return XdgPaths.data_home()


def config_home() -> Path:
    return XdgPaths.config_home()


def cache_home() -> Path:
    return XdgPaths.cache_home()


def workspaces_dir(cache: Path | None = None) -> Path:
    return XdgPaths.workspaces_dir(cache)


def data_dir() -> Path:
    return XdgPaths.data_dir()


def user_dirs(home: Path | None = None) -> dict[str, Path]:
    return XdgPaths.user_dirs(home)


def writer_lock_path(target_dir: Path) -> Path:
    """Stable sibling lock file outside `target_dir` so purge holds it across `rmtree(target_dir)` (OPS-01)."""
    resolved = target_dir.resolve()
    return resolved.parent / f".{resolved.name}.mei.lock"


def is_mei_data_dir(target_dir: Path, *, allow_default: bool = True) -> bool:
    """True if `target_dir` is a Mei-owned data directory safe for recursive purge (OPS-01).

    When `MEI_DATA_DIR` overrides the default XDG path, require a Mei store marker (`mei.db`
    or `mei.db.lock`) or an empty directory before deleting recursively. Never follow symlinks.
    """
    if target_dir.is_symlink() or not target_dir.exists() or not target_dir.is_dir():
        return False
    if any((target_dir / name).exists() for name in ("mei.db", "mei.db.lock")):
        return True
    if allow_default and target_dir.resolve() == (data_home() / "mei").resolve():
        return True
    return not any(target_dir.iterdir())


class WriterLock:
    """Exclusive non-blocking `flock` held on a stable sibling file outside `data_dir` (OPS-01).

    Both `Store` startup and `uninstall --purge` acquire this same sibling lock so a runtime
    cannot start and recreate `mei.db` while a purge transaction is recursively removing `data_dir`.
    """

    def __init__(self, target_dir: Path) -> None:
        self.data_dir = target_dir.resolve()
        self.lock_path = writer_lock_path(self.data_dir)
        self._fd: int = -1
        self._legacy_fd: int = -1

    def acquire(self, *, check_legacy: bool = False) -> bool:
        """Acquire exclusive non-blocking lock. Returns False if another writer already holds it."""
        if self._fd >= 0:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        if check_legacy:
            legacy = self.data_dir / "mei.db.lock"
            legacy_fd = -1
            try:
                legacy_fd = os.open(legacy, os.O_RDWR | os.O_CLOEXEC, 0o600)
                fcntl.flock(legacy_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except FileNotFoundError:
                pass  # absent or removed concurrently
            except BlockingIOError:
                if legacy_fd >= 0:
                    os.close(legacy_fd)
                os.close(fd)
                return False
            except BaseException:
                if legacy_fd >= 0:
                    os.close(legacy_fd)
                os.close(fd)
                raise
            else:
                self._legacy_fd = legacy_fd
        self._fd = fd
        return True

    def release(self) -> None:
        """Release all held lock descriptors idempotently."""
        if self._legacy_fd >= 0:
            fd, self._legacy_fd = self._legacy_fd, -1
            with contextlib.suppress(OSError):
                os.close(fd)
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            with contextlib.suppress(OSError):
                os.close(fd)


# ── Background asyncio task tracking ─────────────────────────────────────────


_running: set[asyncio.Task] = set()


def spawn(work: Coroutine[Any, Any, object]) -> asyncio.Task:
    """Start fire-and-forget `work` on the running loop, retaining a strong reference and logging failures."""
    task = asyncio.get_running_loop().create_task(work, name=getattr(work, "__qualname__", None))
    _running.add(task)
    task.add_done_callback(_finished)
    return task


async def drain(timeout: float = 3.0) -> None:
    """Cancel and await all tracked background tasks on shutdown."""
    pending = [t for t in list(_running) if not t.done()]
    if not pending:
        return
    for task in pending:
        task.cancel()
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(timeout):
            await asyncio.gather(*pending, return_exceptions=True)


def _finished(task: asyncio.Task) -> None:
    _running.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("%s failed", task.get_name(), exc_info=task.exception())


# ── On-demand idle-expiring resource supervisor ──────────────────────────────


class OnDemandResource[T]:
    """Lazy, idle-expiring lifecycle manager for costly resources (GPU speech worker, screen session)."""

    def __init__(self, name: str, start: Callable[[], Awaitable[T]], stop: Callable[[T], Awaitable[None]],
                 idle_s: float) -> None:
        self.name = name
        self.idle_s = idle_s
        self.error = ""
        self._start = start
        self._stop = stop
        self._starting: asyncio.Task[T] | None = None
        self._value: T | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._stopping: asyncio.Task[None] | None = None
        self._epoch = 0
        self._closing = 0
        self._not_closing = asyncio.Event()
        self._not_closing.set()

    @property
    def ready(self) -> T | None:
        """The resource if currently up, without waiting or starting it."""
        return self._value

    def warm(self) -> None:
        """Start ahead of use without waiting."""
        if self._value is None and self._starting is None and self._closing == 0:
            self._begin()

    async def get(self) -> T:
        """Return the resource, starting it if needed, and reset the idle timer."""
        while self._value is None:
            if self._closing > 0:
                await self._not_closing.wait()
                continue
            if self._starting is None:
                self._begin()
            starting = self._starting
            assert starting is not None
            await asyncio.shield(starting)
        value = self._value
        self.touch()
        return value

    def touch(self) -> None:
        """Record a use and restart the idle expiration timer."""
        if self._value is None:
            return
        if self._idle is not None:
            self._idle.cancel()
        self._idle = asyncio.get_running_loop().call_later(self.idle_s, self._expire)

    async def close(self) -> None:
        """Stop the resource now (shutdown or config reload), fencing concurrent `get()`/`warm()` calls."""
        self._epoch += 1
        self._closing += 1
        self._not_closing.clear()
        try:
            while self._starting is not None or self._stopping is not None or self._value is not None:
                if self._starting is not None:
                    starting, self._starting = self._starting, None
                    starting.cancel()
                    with contextlib.suppress(BaseException):
                        await starting
                if self._stopping is not None:
                    await asyncio.shield(self._stopping)
                await self._release()
        finally:
            self._closing -= 1
            if self._closing == 0:
                self._not_closing.set()

    def _begin(self) -> None:
        epoch = self._epoch
        self._starting = asyncio.ensure_future(self._run_start(epoch))
        self._starting.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def _run_start(self, epoch: int) -> T:
        if self._stopping is not None:
            await asyncio.shield(self._stopping)
        try:
            value = await self._start()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.error = getattr(e, "message", "") or str(e) or type(e).__name__
            log.warning("%s didn't start: %s", self.name, self.error)
            raise
        finally:
            if self._starting is asyncio.current_task():
                self._starting = None
        if self._epoch != epoch or self._closing > 0:
            try:
                await self._stop(value)
            except Exception:
                log.exception("stopping %s after superseded start failed", self.name)
            raise asyncio.CancelledError
        self._value, self.error = value, ""
        self.touch()
        log.info("%s is up", self.name)
        return value

    def _expire(self) -> None:
        self._idle = None
        if self._value is not None and self._stopping is None:
            self._stopping = asyncio.ensure_future(self._expired())

    async def _expired(self) -> None:
        try:
            log.info("%s idle for %.0f s: stopping", self.name, self.idle_s)
            await self._release()
        finally:
            self._stopping = None

    async def _release(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        value, self._value = self._value, None
        if value is not None:
            try:
                await self._stop(value)
            except Exception:
                log.exception("stopping %s failed", self.name)
