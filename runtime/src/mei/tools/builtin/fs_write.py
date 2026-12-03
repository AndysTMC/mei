"""Changing the file system: write, edit, move, make folders, trash (§9.3).

Nothing here destroys data: overwritten files are backed up first, moves never replace an
existing file, and deleting means the freedesktop trash. Each action keeps an undo record, so its
effects are `local` with `undo=recorded`, and each can check its own postcondition and, after a
crash mid-run, probe whether it happened. Every change goes through the folders policy judged,
held open, so a link swapped in after the check can't send it elsewhere (fs_at.py).
"""

import asyncio
import datetime
import hashlib
import os
import stat
import threading
from contextlib import suppress
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, unquote

import msgspec

from mei.domain.constants import FileLimits
from mei.domain.states import Disposition
from mei.tools.base import (LOCAL_UNDOABLE, ActionContext, ActionResult, Capability, CapabilityError, CheckResult, Effects,
                            Env, Resource)

from .fs_at import (ExpectedFile, FileChangedError, Folder, PartialMoveError, backup_async, entry, folder, held_file,
                    judged_path, look, move_at, open_file, rename_noreplace, run_with_dup_fds, temp_name,
                    write_atomic_async)
from .fs_read import resolve_existing

MAX_WRITE_CHARS = FileLimits.MAX_WRITE_CHARS
MAX_EDIT_BYTES = 10 * 1024 * 1024


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def target(env: Env, value: str) -> Path:
    try:
        return env.path(value)
    except ValueError as e:
        raise CapabilityError("invalid", str(e)) from None


def write_resource(env: Env, value: str, role: str) -> list[Resource]:
    return [Resource(kind="path", value=str(target(env, value)), access="write", role=role)]


def _clean_temp(ctx: ActionContext, path: Path) -> None:
    """Remove a temp file a crash left beside `path` (judged), through its held folder."""
    try:
        with folder(ctx.env, path.parent) as held:
            os.unlink(temp_name(ctx.action_id), dir_fd=held.fd)
    except FileNotFoundError:
        pass
    except CapabilityError as e:
        if e.error_class != "not_found":
            raise


def _read(ctx: ActionContext, path: Path, *, max_bytes: int = MAX_EDIT_BYTES) -> bytes | None:
    """The judged file's bytes (up to `max_bytes`), read through its held folder; None if no regular
    file is there or it exceeds `max_bytes`. A link swapped in raises `changed`: the caller can't
    tell, rather than reading somewhere else."""
    try:
        with held_file(ctx.env, path) as fd, os.fdopen(os.dup(fd), "rb") as f:
            if os.fstat(f.fileno()).st_size > max_bytes:
                return None
            data = f.read(max_bytes + 1)
            return None if len(data) > max_bytes else data
    except CapabilityError as e:
        if e.error_class in ("not_found", "invalid"):
            return None
        raise


# ── fs.write_text ───────────────────────────────────────────────────────────


class WriteParams(msgspec.Struct, kw_only=True):
    path: str
    text: Annotated[str, msgspec.Meta(max_length=MAX_WRITE_CHARS)]
    overwrite: Annotated[bool, msgspec.Meta(description="Replace the file if it exists (a backup is kept)")] = False


class FsWriteText(Capability):
    name = "fs.write_text"
    summary = "Write a text file, creating missing folders. Set overwrite to replace an existing file."
    Params = WriteParams

    def effects(self, p: WriteParams, env: Env) -> Effects:
        return LOCAL_UNDOABLE

    def resources(self, p: WriteParams, env: Env) -> list[Resource]:
        return write_resource(env, p.path, "path")

    def describe(self, p: WriteParams, env: Env) -> str:
        verb = "Replace" if p.overwrite else "Create"
        return f"{verb} {p.path} ({len(p.text)} characters)"

    async def run(self, p: WriteParams, ctx: ActionContext) -> ActionResult:
        env = ctx.env
        path = judged_path(ctx, "path", target(env, p.path))
        exists = CapabilityError("exists", f"{env.show(path)} already exists; set overwrite to replace it")
        with folder(env, path.parent, create=True) as parent:
            st = entry(parent.fd, path.name)
            if st is not None and stat.S_ISDIR(st.st_mode):
                raise CapabilityError("invalid", f"{env.show(path)} is a folder")
            saved = None
            if st is not None:
                if not p.overwrite:
                    raise exists
                try:
                    file_fd = open_file(env, parent.fd, path.name, path)
                except PermissionError:
                    raise CapabilityError("permission", f"no permission to read {env.show(path)}") from None
                try:
                    saved = await backup_async(ctx, file_fd, path.name, label=env.show(path))
                finally:
                    os.close(file_fd)
            try:
                await write_atomic_async(parent.fd, path.name, p.text.encode(), ctx.action_id,
                                         replace=st is not None, mode_of=st)
            except FileExistsError:
                raise exists from None  # made meanwhile: still never replaced without asking
            except PermissionError:
                raise CapabilityError("permission", f"no permission to write {env.show(path)}") from None
            created = parent.created
        verb = "Replaced" if saved else "Created"
        return ActionResult(ok=True, observation=f"{verb} {env.show(path)} ({len(p.text)} characters)",
                            summary=f"{verb} {env.show(path)}",
                            undo={"kind": "write", "path": str(path), "backup": saved, "created_dirs": created})

    async def verify(self, p: WriteParams, result: ActionResult, ctx: ActionContext) -> CheckResult:
        path = judged_path(ctx, "path", target(ctx.env, p.path))
        data = await asyncio.to_thread(_read, ctx, path)
        ok = data is not None and sha256(data) == sha256(p.text.encode())
        return CheckResult(status="passed" if ok else "failed", detail="" if ok else "the file doesn't hold the text")

    async def probe(self, p: WriteParams, ctx: ActionContext) -> Disposition:
        path = judged_path(ctx, "path", target(ctx.env, p.path))
        await asyncio.to_thread(_clean_temp, ctx, path)
        data = await asyncio.to_thread(_read, ctx, path)
        if data is not None and sha256(data) == sha256(p.text.encode()):
            return Disposition.CONFIRMED
        return Disposition.NONE  # writes replace the file in one step: either the new text is there or it isn't


# ── fs.edit ─────────────────────────────────────────────────────────────────


class EditParams(msgspec.Struct, kw_only=True):
    path: str
    old: Annotated[str, msgspec.Meta(min_length=1, description="Exact text to find")]
    new: Annotated[str, msgspec.Meta(description="Text to put in its place")]
    count: Annotated[int, msgspec.Meta(ge=1, description="How many occurrences there must be; all are replaced")] = 1


class FsEdit(Capability):
    name = "fs.edit"
    summary = "Replace exact text in a text file. Fails unless the text occurs exactly `count` times."
    Params = EditParams

    def effects(self, p: EditParams, env: Env) -> Effects:
        return LOCAL_UNDOABLE

    def resources(self, p: EditParams, env: Env) -> list[Resource]:
        return write_resource(env, p.path, "path")

    def describe(self, p: EditParams, env: Env) -> str:
        return f"Edit {p.path}: replace {p.count} occurrence{'s' if p.count != 1 else ''} of “{_clip(p.old)}”"

    async def run(self, p: EditParams, ctx: ActionContext) -> ActionResult:
        env = ctx.env
        path = judged_path(ctx, "path", resolve_existing(env, p.path, want_dir=False))
        with folder(env, path.parent) as parent:
            try:
                file_fd = open_file(env, parent.fd, path.name, path)
            except PermissionError:
                raise CapabilityError("permission", f"no permission to read {env.show(path)}") from None
            with os.fdopen(file_fd, "rb") as f:
                mode = os.fstat(f.fileno())
                if mode.st_size > MAX_EDIT_BYTES:
                    raise CapabilityError("invalid", f"{env.show(path)} is larger than {MAX_EDIT_BYTES // (1024 * 1024)} MB")
                raw = f.read(MAX_EDIT_BYTES + 1)
                if len(raw) > MAX_EDIT_BYTES:
                    raise CapabilityError("invalid", f"{env.show(path)} is larger than {MAX_EDIT_BYTES // (1024 * 1024)} MB")
                if b"\0" in raw[:8192]:
                    raise CapabilityError("invalid", f"{env.show(path)} is a binary file")
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise CapabilityError("invalid", f"{env.show(path)} isn't valid UTF-8 text") from None
                found = text.count(p.old)
                if found != p.count:
                    raise CapabilityError("invalid", f"the text occurs {found} time{'s' if found != 1 else ''} in "
                                                     f"{env.show(path)}, not {p.count}")
                projected = len(raw) + found * (len(p.new.encode("utf-8")) - len(p.old.encode("utf-8")))
                if projected > MAX_EDIT_BYTES:
                    raise CapabilityError("invalid", f"editing {env.show(path)} would exceed "
                                                     f"{MAX_EDIT_BYTES // (1024 * 1024)} MB")
                saved = await backup_async(ctx, f.fileno(), path.name, label=env.show(path))  # exactly what was read, for undo
                expected = ExpectedFile(mode.st_dev, mode.st_ino, mode.st_mtime_ns, mode.st_size, sha256(raw), MAX_EDIT_BYTES)
            try:
                await write_atomic_async(parent.fd, path.name, text.replace(p.old, p.new).encode("utf-8"), ctx.action_id,
                                         replace=True, mode_of=mode, expected=expected)
            except FileChangedError:
                await asyncio.to_thread(_unlink_quiet, Path(saved))
                raise CapabilityError(
                    "changed",
                    f"{env.show(path)} changed while Mei was editing it, so nothing was overwritten. Read it again first.",
                ) from None
            except PermissionError:
                raise CapabilityError("permission", f"no permission to write {env.show(path)}") from None
        return ActionResult(ok=True, observation=f"Edited {env.show(path)} ({found} replacement{'s' if found != 1 else ''})",
                            summary=f"Edited {env.show(path)}", undo={"kind": "edit", "path": str(path), "backup": saved})

    async def verify(self, p: EditParams, result: ActionResult, ctx: ActionContext) -> CheckResult:
        saved = Path((result.undo or {}).get("backup", ""))  # Mei's own copy
        path = judged_path(ctx, "path", target(ctx.env, p.path))
        current = await asyncio.to_thread(_read, ctx, path)
        before = await asyncio.to_thread(_read_backup_utf8, saved)
        try:
            ok = before is not None and current is not None and current.decode("utf-8") == before.replace(p.old, p.new)
        except UnicodeDecodeError:
            ok = False
        return CheckResult(status="passed" if ok else "failed")

    async def probe(self, p: EditParams, ctx: ActionContext) -> Disposition:
        path = judged_path(ctx, "path", target(ctx.env, p.path))
        await asyncio.to_thread(_clean_temp, ctx, path)
        saved = ctx.backup_dir / path.name
        data = await asyncio.to_thread(_read, ctx, path)
        before = await asyncio.to_thread(_read_backup_utf8, saved)
        if before is None or data is None:
            return Disposition.NONE if data is not None else Disposition.UNKNOWN
        try:
            current = data.decode("utf-8")
        except UnicodeDecodeError:
            return Disposition.UNKNOWN
        if current == before.replace(p.old, p.new):
            return Disposition.CONFIRMED
        return Disposition.NONE if current == before else Disposition.UNKNOWN


def _unlink_quiet(path: Path) -> None:
    with suppress(OSError):
        path.unlink(missing_ok=True)


def _read_backup_utf8(saved: Path) -> str | None:
    """Decode Mei's backup bytes without universal-newline translation, matching `FsEdit.run()` (REL-104)."""
    if not saved.is_file():
        return None
    try:
        return saved.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


# ── fs.move ─────────────────────────────────────────────────────────────────


class MoveParams(msgspec.Struct, kw_only=True):
    source: str
    destination: Annotated[str, msgspec.Meta(
        description="New path, or a folder to move into (an existing one, or end it with /); "
                    "missing folders are created")]


class FsMove(Capability):
    name = "fs.move"
    summary = "Move or rename a file or folder. Never replaces an existing file."
    Params = MoveParams
    timeout_s = 120.0

    def effects(self, p: MoveParams, env: Env) -> Effects:
        return LOCAL_UNDOABLE

    def resources(self, p: MoveParams, env: Env) -> list[Resource]:
        source, dest = self._paths(p, env)
        return [Resource(kind="path", value=str(source), access="write", role="source"),
                Resource(kind="path", value=str(dest), access="write", role="destination")]

    def describe(self, p: MoveParams, env: Env) -> str:
        return f"Move {p.source} to {p.destination}"

    def _paths(self, p: MoveParams, env: Env) -> tuple[Path, Path]:
        source = target(env, p.source)
        dest = target(env, p.destination)
        # Into a folder: one that exists, or one written with a trailing slash ("Invoices/2026/").
        if p.destination.rstrip().endswith("/") or (dest.is_dir() and dest != source):
            dest = dest / source.name
        return source, dest

    async def run(self, p: MoveParams, ctx: ActionContext) -> ActionResult:
        env = ctx.env
        source = judged_path(ctx, "source", resolve_existing(env, p.source, follow=False), follow=False)
        dest = judged_path(ctx, "destination", self._paths(p, env)[1])
        if dest == source:
            raise CapabilityError("invalid", f"{env.show(source)} is already there")
        exists = CapabilityError("exists", f"{env.show(dest)} already exists; choose another name")
        if dest.exists() or dest.is_symlink():
            raise exists
        if source in dest.parents:
            raise CapabilityError("invalid", "a folder can't be moved into itself")
        with folder(env, source.parent) as src:
            if entry(src.fd, source.name) is None:
                raise CapabilityError("not_found", f"{env.show(source)} doesn't exist")
            with folder(env, dest.parent, create=True) as dst:
                # REL-105: atomic FD handoff so queued cancellation never leaks duplicated FDs.
                cancel = threading.Event()
                src_path, dst_path = src.path, dst.path
                try:
                    await run_with_dup_fds(
                        (src.fd, dst.fd),
                        lambda duped: move_at(
                            Folder(duped[0], src_path), source.name,
                            Folder(duped[1], dst_path), dest.name,
                            cancel=cancel,
                        ),
                        cancel=cancel,
                    )
                except FileExistsError:
                    raise exists from None
                except PartialMoveError as e:
                    raise CapabilityError(
                        "changed",
                        e.strerror or "source changed while being moved; partial copy and source were kept",
                        disposition=Disposition.UNKNOWN,
                    ) from None
                created = dst.created
        return ActionResult(ok=True, observation=f"Moved {env.show(source)} to {env.show(dest)}",
                            summary=f"Moved {source.name} to {env.show(dest.parent)}",
                            undo={"kind": "move", "from": str(dest), "to": str(source), "created_dirs": created})

    async def verify(self, p: MoveParams, result: ActionResult, ctx: ActionContext) -> CheckResult:
        dest = Path((result.undo or {})["from"])  # both as the run acted on them: judged
        source = Path((result.undo or {})["to"])
        ok = await asyncio.to_thread(
            lambda: look(ctx.env, dest, follow=False) is not None and look(ctx.env, source, follow=False) is None,
        )
        return CheckResult(status="passed" if ok else "failed")

    async def probe(self, p: MoveParams, ctx: ActionContext) -> Disposition:
        def _probe() -> Disposition:
            env = ctx.env
            source = Path(ctx.judged["source"][0]) if ctx.judged.get("source") else target(env, p.source)
            if ctx.judged.get("destination"):
                dest = Path(ctx.judged["destination"][0])
                moved = look(env, dest, follow=False) is not None
            else:
                dest_raw = target(env, p.destination)
                dest_st = look(env, dest_raw, follow=False)
                src_st = look(env, source, follow=False)
                into_dir = p.destination.rstrip().endswith("/") or (
                    dest_st is not None and stat.S_ISDIR(dest_st.st_mode) and dest_raw != source
                    and (src_st is None or not stat.S_ISDIR(src_st.st_mode)))
                dest = dest_raw / source.name if into_dir else dest_raw
                moved = look(env, dest, follow=False) is not None
            there = look(env, source, follow=False) is not None
            if moved and not there:
                return Disposition.CONFIRMED
            if there and not moved:
                return Disposition.NONE
            return Disposition.UNKNOWN  # both or neither: a copy across drives stopped part way

        return await asyncio.to_thread(_probe)


# ── fs.make_dir ─────────────────────────────────────────────────────────────


class MakeDirParams(msgspec.Struct, kw_only=True):
    path: str


class FsMakeDir(Capability):
    name = "fs.make_dir"
    summary = "Create a folder, and any missing folders above it."
    Params = MakeDirParams
    idempotent = True

    def effects(self, p: MakeDirParams, env: Env) -> Effects:
        return LOCAL_UNDOABLE

    def resources(self, p: MakeDirParams, env: Env) -> list[Resource]:
        return write_resource(env, p.path, "path")

    def describe(self, p: MakeDirParams, env: Env) -> str:
        return f"Create the folder {p.path}"

    async def run(self, p: MakeDirParams, ctx: ActionContext) -> ActionResult:
        env = ctx.env
        path = judged_path(ctx, "path", target(env, p.path))
        if path.exists() and not path.is_dir():
            raise CapabilityError("exists", f"{env.show(path)} exists and is not a folder")
        with folder(env, path, create=True) as made:
            created = made.created
        if not created:
            return ActionResult(ok=True, observation=f"{env.show(path)} already exists", summary=f"{env.show(path)} exists",
                                undo={"kind": "make_dir", "created": []})
        return ActionResult(ok=True, observation=f"Created {env.show(path)}", summary=f"Created {env.show(path)}",
                            undo={"kind": "make_dir", "created": created})

    async def verify(self, p: MakeDirParams, result: ActionResult, ctx: ActionContext) -> CheckResult:
        st = look(ctx.env, judged_path(ctx, "path", target(ctx.env, p.path)))
        return CheckResult(status="passed" if st is not None and stat.S_ISDIR(st.st_mode) else "failed")


# ── fs.trash ────────────────────────────────────────────────────────────────


class TrashParams(msgspec.Struct, kw_only=True):
    path: str


class FsTrash(Capability):
    name = "fs.trash"
    summary = "Move a file or folder to the trash, where it can be restored."
    Params = TrashParams

    def effects(self, p: TrashParams, env: Env) -> Effects:
        return LOCAL_UNDOABLE

    def resources(self, p: TrashParams, env: Env) -> list[Resource]:
        return write_resource(env, p.path, "path")

    def describe(self, p: TrashParams, env: Env) -> str:
        return f"Move {p.path} to the trash"

    async def run(self, p: TrashParams, ctx: ActionContext) -> ActionResult:
        env = ctx.env
        path = judged_path(ctx, "path", resolve_existing(env, p.path, follow=False), follow=False)
        trashed, info = trash(env, path)
        return ActionResult(ok=True, observation=f"Moved {env.show(path)} to the trash",
                            summary=f"Trashed {path.name}",
                            undo={"kind": "trash", "trashed": str(trashed), "info": str(info), "original": str(path)})

    async def verify(self, p: TrashParams, result: ActionResult, ctx: ActionContext) -> CheckResult:
        undo = result.undo or {}
        ok = (look(ctx.env, Path(undo["trashed"]), follow=False) is not None
              and look(ctx.env, Path(undo["original"]), follow=False) is None)
        return CheckResult(status="passed" if ok else "failed")

    async def probe(self, p: TrashParams, ctx: ActionContext) -> Disposition:
        path = judged_path(ctx, "path", target(ctx.env, p.path), follow=False)
        there = look(ctx.env, path, follow=False) is not None
        if find_trashed(ctx.env, path) is not None and not there:
            return Disposition.CONFIRMED
        return Disposition.NONE if there else Disposition.UNKNOWN


def trash(env: Env, path: Path) -> tuple[Path, Path]:
    """Move `path` (judged, without links) into the home trash (freedesktop Trash spec 1.0) and
    return (file, info). The item, the trash's `files`, and its `info` are each reached through a
    held folder."""
    root = Path(os.path.realpath(env.trash_dir))
    stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    with folder(env, path.parent) as src, folder(env, root / "files", create=True, mode=0o700) as files, \
            folder(env, root / "info", create=True, mode=0o700) as info:
        item = entry(src.fd, path.name)
        if item is None:
            raise CapabilityError("not_found", f"{env.show(path)} doesn't exist")
        if item.st_dev != os.fstat(files.fd).st_dev:
            raise CapabilityError("unavailable", f"{env.show(path)} is on another drive; Mei can only trash files on "
                                                 "the drive that holds your home folder")
        for n in range(1, 10_000):
            name = path.name if n == 1 else _numbered(path.name, n)
            record = f"{name}.trashinfo"
            try:
                fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                             dir_fd=info.fd)
            except FileExistsError:
                continue
            with os.fdopen(fd, "w") as f:
                f.write(f"[Trash Info]\nPath={quote(str(path))}\nDeletionDate={stamp}\n")
            try:
                rename_noreplace(src.fd, path.name, files.fd, name)
            except FileExistsError:
                os.unlink(record, dir_fd=info.fd)
                continue
            except OSError:
                os.unlink(record, dir_fd=info.fd)
                raise
            return root / "files" / name, root / "info" / record
    raise CapabilityError("failed", "couldn't find a free name in the trash")


def find_trashed(env: Env, original: Path) -> Path | None:
    info = env.trash_dir / "info"
    if not info.is_dir():
        return None
    for record in sorted(info.glob("*.trashinfo"), key=lambda e: e.stat().st_mtime, reverse=True):
        for line in record.read_text(errors="replace").splitlines():
            if line.startswith("Path=") and unquote(line[5:]) == str(original):
                return env.trash_dir / "files" / record.name.removesuffix(".trashinfo")
    return None


def _numbered(name: str, n: int) -> str:
    stem, dot, ext = name.rpartition(".")
    return f"{stem}.{n}.{ext}" if dot and stem else f"{name}.{n}"


def _clip(text: str, width: int = 40) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= width else one_line[:width - 1] + "…"
