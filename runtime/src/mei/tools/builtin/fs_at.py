"""File operations that change what policy judged, not wherever a link leads by the time they run
(decision 0014).

Policy judges an action's paths by where they really lead and checks them again just before the
run (decision 0010). Something else on the machine could still swap a folder on the way for a link
after that check, and a path-based write would follow it. So the run takes the judged path (it
has no links in it: it was resolved), checks the path it was given still leads there, then walks
it from `/` one folder at a time with `O_NOFOLLOW` and holds the last folder open. A link anywhere
on the way stops the walk. Everything after acts relative to the held folder, which no later swap
can redirect, and never follows a link in the last component either.
"""

import asyncio
import ctypes
import errno
import hashlib
import os
import stat
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from mei.domain.constants import FileLimits
from mei.tools.base import ActionContext, CapabilityError, Env


class PartialMoveError(OSError):
    """Cross-volume move copied data but retained source because equivalence could not be proven (REL-01)."""


class FileChangedError(OSError):
    """Target file changed on disk between reading and replacing it (REL-102)."""


@dataclass(frozen=True)
class ExpectedFile:
    """Version snapshot of a regular file read prior to editing, verified before replacement."""

    dev: int
    ino: int
    mtime_ns: int
    size: int
    digest: str
    max_bytes: int


_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# O_NONBLOCK: a named pipe with no writer would otherwise hold the open (and the runtime) until one
# came; it opens at once and is then refused as not a regular file. Reads of regular files are unaffected.
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2
_CHUNK = 1 << 20


def changed(env: Env, path: Path) -> CapabilityError:
    return CapabilityError("changed", f"{env.show(path)} changed since Mei checked it (a folder on the way is now a "
                                      "link), so Mei didn't touch it")


def judged_path(ctx: ActionContext, role: str, given: Path, *, follow: bool = True, index: int = 0) -> Path:
    """Where this action may act for `role` (its `index`-th resource with that role). The path the
    run was given must still lead where policy judged it does (policy follows every link, the last
    one too); if it leads elsewhere now, something changed after the check.

    With `follow`, that judged path is where it acts. Without it (moving or trashing an item, which
    acts on a link itself, not on what it points to), it acts on the item at the end of the given
    path, reached through its folder's link-free path."""
    real = Path(os.path.realpath(given))
    values = ctx.judged.get(role, ())
    judged = values[index] if index < len(values) else None
    if role in ctx.judged and (judged is None or Path(judged) != real):
        raise changed(ctx.env, given)
    if not follow:
        return Path(os.path.realpath(given.parent)) / given.name
    return Path(judged) if judged is not None else real


@dataclass
class Folder:
    fd: int
    path: Path
    created: list[str] = field(default_factory=list)  # folders the walk made, outermost first (for undo)


@contextmanager
def folder(env: Env, path: Path, *, create: bool = False, mode: int = 0o777) -> Iterator[Folder]:
    """Hold the folder at `path` (absolute, without links) open, reached without following any link.
    With `create`, missing folders are made on the way."""
    opened = _walk(env, path, create, mode)
    try:
        yield opened
    finally:
        os.close(opened.fd)


def _walk(env: Env, path: Path, create: bool, mode: int) -> Folder:
    if not path.is_absolute():
        raise ValueError(f"{path} isn't absolute")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    held = Folder(fd, path)
    here = Path("/")
    try:
        for part in path.parts[1:]:
            here = here / part
            held.fd = _step(env, held, part, here, create, mode)
        return held
    except BaseException:
        os.close(held.fd)
        raise


def _step(env: Env, held: Folder, part: str, here: Path, create: bool, mode: int) -> int:
    """Open `part` inside the held folder, closing the held one. Returns the new folder's fd."""
    try:
        try:
            nxt = os.open(part, _DIR, dir_fd=held.fd)
        except FileNotFoundError:
            if not create:
                raise CapabilityError("not_found", f"{env.show(here)} doesn't exist") from None
            try:
                os.mkdir(part, mode, dir_fd=held.fd)
                held.created.append(str(here))
            except FileExistsError:
                pass  # made meanwhile; opening it says whether it is a folder
            nxt = os.open(part, _DIR, dir_fd=held.fd)
    except NotADirectoryError:
        raise _not_a_folder(env, held.fd, part, here) from None
    except PermissionError:
        raise CapabilityError("permission", f"Mei isn't allowed into {env.show(here)}") from None
    os.close(held.fd)
    return nxt


def _not_a_folder(env: Env, dir_fd: int, name: str, here: Path) -> CapabilityError:
    if stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
        return changed(env, here)
    return CapabilityError("invalid", f"{env.show(here)} exists and is not a folder")


def entry(dir_fd: int, name: str) -> os.stat_result | None:
    """What is at `name` in the folder, itself and not what it links to; None if nothing is."""
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def open_file(env: Env, dir_fd: int, name: str, path: Path) -> int:
    """Open a regular file for reading, never through a link."""
    try:
        fd = os.open(name, _FILE, dir_fd=dir_fd)
    except FileNotFoundError:
        raise CapabilityError("not_found", f"{env.show(path)} doesn't exist") from None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise changed(env, path) from None
        raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise CapabilityError("invalid", f"{env.show(path)} is not a regular file")
    return fd


def look(env: Env, path: Path, *, follow: bool = True) -> os.stat_result | None:
    """What is at `path` now, for a check or a probe: None if nothing is. The folders on the way are
    walked without following links, from where they really lead now. With `follow`, the item is
    where `path` leads; without, it is the item at the end of `path` itself (a link stays a link).
    A link swapped in during the look raises `changed`, so a check can say it couldn't tell."""
    where = Path(os.path.realpath(path if follow else path.parent))
    target = where if follow else where / path.name
    try:
        with folder(env, target.parent) as held:
            st = entry(held.fd, target.name)
    except CapabilityError as e:
        if e.error_class == "not_found":
            return None
        raise
    if follow and st is not None and stat.S_ISLNK(st.st_mode):
        raise changed(env, path)
    return st


def names(env: Env, path: Path) -> list[str]:
    """The entries of the folder `path` leads to, read from the folder held open."""
    with folder(env, Path(os.path.realpath(path))) as held:
        return os.listdir(held.fd)


@contextmanager
def held_file(env: Env, path: Path) -> Iterator[int]:
    """The regular file at `path` (absolute, without links) open for reading, reached through its held
    folder and never through a link."""
    with folder(env, path.parent) as parent:
        fd = open_file(env, parent.fd, path.name, path)
    try:
        yield fd
    finally:
        os.close(fd)


def backup(
    ctx: ActionContext,
    file_fd: int,
    name: str,
    *,
    max_bytes: int | None = None,
    label: str = "",
) -> str:
    """Copy the open file into this action's backups, bounded by `FileLimits.MAX_BACKUP_BYTES` (PERF-01)."""
    limit = FileLimits.MAX_BACKUP_BYTES if max_bytes is None else max_bytes
    st = os.fstat(file_fd)
    what = label or name
    if st.st_size > limit:
        raise CapabilityError(
            "invalid",
            f"{what} is larger than {limit // (1024 * 1024)} MB, so Mei refused to back it up before overwriting",
        )
    ctx.backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    copy = ctx.backup_dir / name
    os.lseek(file_fd, 0, os.SEEK_SET)
    written = 0
    try:
        with open(copy, "wb") as out:
            while chunk := os.read(file_fd, _CHUNK):
                written += len(chunk)
                if written > limit:
                    raise CapabilityError(
                        "invalid",
                        f"{what} exceeded {limit // (1024 * 1024)} MB while backing up",
                    )
                out.write(chunk)
        os.chmod(copy, stat.S_IMODE(st.st_mode))
        os.utime(copy, ns=(st.st_atime_ns, st.st_mtime_ns))
    except BaseException:
        with suppress(OSError):
            copy.unlink(missing_ok=True)
        raise
    return str(copy)


async def run_with_dup_fds[T](
    fds: Sequence[int],
    fn: Callable[..., T],
    *args: object,
    cancel: threading.Event | None = None,
) -> T:
    """Duplicate `fds` and run `fn(duped_fds, *args)` off the event loop with atomic FD ownership (REL-105).

    Either the worker thread takes exclusive ownership and closes all duplicated descriptors in its
    `finally:`, or cancellation before worker start claims ownership and closes them on the caller
    thread — preventing both FD leaks and FD reuse races.
    """
    duped: list[int] = []
    try:
        for fd in fds:
            duped.append(os.dup(fd))
    except BaseException:
        for d in duped:
            with suppress(OSError):
                os.close(d)
        raise

    lock = threading.Lock()
    owner = "caller"  # "caller" -> "worker" | "aborted"

    def _run() -> T:
        nonlocal owner
        with lock:
            if owner != "caller":
                raise asyncio.CancelledError
            owner = "worker"
        try:
            return fn(tuple(duped), *args)
        finally:
            for d in duped:
                with suppress(OSError):
                    os.close(d)

    try:
        return await asyncio.to_thread(_run)
    except BaseException:
        if cancel is not None:
            cancel.set()
        with lock:
            close_here = owner == "caller"
            if close_here:
                owner = "aborted"
        if close_here:
            for d in duped:
                with suppress(OSError):
                    os.close(d)
        raise


async def backup_async(
    ctx: ActionContext,
    file_fd: int,
    name: str,
    *,
    max_bytes: int | None = None,
    label: str = "",
) -> str:
    """Run `backup()` off the event loop using a worker-owned duplicated descriptor (PERF-01, REL-105)."""
    return await run_with_dup_fds(
        (file_fd,),
        lambda duped: backup(ctx, duped[0], name, max_bytes=max_bytes, label=label),
    )


async def write_atomic_async(
    dir_fd: int,
    name: str,
    data: bytes,
    action_id: str,
    *,
    replace: bool,
    mode_of: os.stat_result | None = None,
    expected: ExpectedFile | None = None,
) -> None:
    """Run `write_atomic()` off the event loop with a worker-owned duplicated dir_fd (PERF-01, REL-105)."""
    await run_with_dup_fds(
        (dir_fd,),
        lambda duped: write_atomic(duped[0], name, data, action_id, replace=replace, mode_of=mode_of, expected=expected),
    )


def _matches_expected(dir_fd: int, name: str, expected: ExpectedFile) -> bool:
    """True only if `name` inside `dir_fd` is still a regular file matching `expected` metadata and bytes."""
    try:
        fd = os.open(name, _FILE, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        if (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size) != (
            expected.dev, expected.ino, expected.mtime_ns, expected.size,
        ):
            return False
        digest = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, min(_CHUNK, expected.max_bytes - total + 1)):
            total += len(chunk)
            if total > expected.max_bytes:
                return False
            digest.update(chunk)
        return total == expected.size and digest.hexdigest() == expected.digest
    except OSError:
        return False
    finally:
        os.close(fd)


def _replace_checked(dir_fd: int, temp: str, name: str, action_id: str, expected: ExpectedFile) -> bool:
    """Atomically replace `name` with `temp` only if `name` still matches `expected`.

    Uses Linux `renameat2(RENAME_EXCHANGE)` when available so the displaced file is verified before
    unlinking and any concurrent save is restored (or preserved as a conflict copy) instead of lost.
    Returns True if `temp` was already cleaned up or preserved and must NOT be unlinked by the caller.
    """
    if not _matches_expected(dir_fd, name, expected):
        raise FileChangedError(errno.EAGAIN, "file changed before replace", name)
    if _renameat2 is not None:
        raw_temp, raw_name = os.fsencode(temp), os.fsencode(name)
        if _renameat2(dir_fd, raw_temp, dir_fd, raw_name, _RENAME_EXCHANGE) == 0:
            if _matches_expected(dir_fd, temp, expected):
                with suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=dir_fd)
                return True
            # A concurrent save landed right as we swapped: restore it atomically if possible.
            if _renameat2(dir_fd, raw_temp, dir_fd, raw_name, _RENAME_EXCHANGE) == 0:
                raise FileChangedError(errno.EAGAIN, "file changed concurrently during replace", name)
            conflict = f"{name}.mei-conflict-{action_id[:8]}"
            with suppress(OSError):
                rename_noreplace(dir_fd, temp, dir_fd, conflict)
                raise FileChangedError(errno.EAGAIN, "file changed concurrently; preserved displaced copy", name)
            raise FileChangedError(errno.EAGAIN, "file changed concurrently; kept displaced copy in temp", name)
        err = ctypes.get_errno()
        if err == errno.ENOENT:
            raise FileChangedError(err, os.strerror(err), name)
        if err not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            raise OSError(err, os.strerror(err), name)
    if not _matches_expected(dir_fd, name, expected):
        raise FileChangedError(errno.EAGAIN, "file changed before replace", name)
    os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    return True


def write_atomic(dir_fd: int, name: str, data: bytes, action_id: str, *, replace: bool,
                 mode_of: os.stat_result | None = None, expected: ExpectedFile | None = None) -> None:
    """Write `data` to `name` in the folder in one step: a temp file renamed into place. Without
    `replace`, an existing file is never replaced (FileExistsError). With `expected`, refuses to
    overwrite a file whose version changed since it was read (FileChangedError)."""
    temp = temp_name(action_id)
    # When replacing an existing file, open the temp file 0o600 first so overwriting a private file
    # never briefly exposes its contents under the default umask before fchmod restores its mode.
    fd = os.open(temp, _NEW, 0o600 if mode_of is not None else 0o666, dir_fd=dir_fd)
    keep_temp = False
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if mode_of is not None:
                os.fchmod(f.fileno(), stat.S_IMODE(mode_of.st_mode))
        if replace and expected is not None:
            keep_temp = False
            try:
                _replace_checked(dir_fd, temp, name, action_id, expected)
            except FileChangedError as e:
                if "kept displaced copy in temp" in str(e):
                    keep_temp = True
                raise
        elif replace:
            os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            rename_noreplace(dir_fd, temp, dir_fd, name)
    except BaseException:
        if not keep_temp:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=dir_fd)
        raise


def temp_name(action_id: str) -> str:
    return f".mei-tmp-{action_id}"


def rename_noreplace(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
    """Rename within or between held folders, failing with FileExistsError rather than replacing
    what is at `dst`. Neither name is followed if it is a link."""
    result = _renameat2(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), _RENAME_NOREPLACE) if _renameat2 else -1
    if result == 0:
        return
    err = ctypes.get_errno() if _renameat2 else errno.ENOSYS
    if err not in (errno.EINVAL, errno.ENOSYS):  # EINVAL: this file system can't promise "no replace"
        raise OSError(err, os.strerror(err), dst)
    if entry(dst_fd, dst) is not None:  # checked, then renamed: a narrow window only such file systems have
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
    os.rename(src, dst, src_dir_fd=src_fd, dst_dir_fd=dst_fd)


def _load_renameat2():
    try:
        fn = ctypes.CDLL(None, use_errno=True).renameat2
    except (AttributeError, OSError):
        return None  # glibc before 2.28, or another libc without it
    fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    fn.restype = ctypes.c_int
    return fn


_renameat2 = _load_renameat2()


def move_at(
    src: Folder,
    name: str,
    dst: Folder,
    new_name: str,
    *,
    cancel: threading.Event | None = None,
) -> None:
    """Move `name` out of one held folder into another as `new_name`, never replacing anything there.

    Same-volume moves use atomic `rename_noreplace`. Cross-volume (`EXDEV`) moves perform a verified
    copy and only remove source entries proven unchanged since copy; if any file was modified in place,
    a late child appeared in a copied directory, or cancellation was requested, the source is retained
    and `PartialMoveError` is raised so no data is ever lost (REL-01).
    """
    try:
        rename_noreplace(src.fd, name, dst.fd, new_name)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    if cancel is not None and cancel.is_set():
        raise OSError(errno.ECANCELED, "move cancelled before copying", name)
    st = entry(src.fd, name)
    if st is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
    if stat.S_ISDIR(st.st_mode):
        _move_dir_exdev(src.fd, name, st, dst.fd, new_name, cancel=cancel)
    elif stat.S_ISLNK(st.st_mode):
        link_target = os.readlink(name, dir_fd=src.fd)
        os.symlink(link_target, new_name, dir_fd=dst.fd)
        if cancel is not None and cancel.is_set():
            raise PartialMoveError(errno.ECANCELED, "move cancelled; both copy and source were kept", name)
        now_st = entry(src.fd, name)
        if not _unchanged(now_st, st) or os.readlink(name, dir_fd=src.fd) != link_target:
            raise PartialMoveError(errno.ESTALE, "it changed while being moved; the copy and source were kept", name)
        os.unlink(name, dir_fd=src.fd)
    elif stat.S_ISREG(st.st_mode):
        before, after = _copy_file(src.fd, name, dst.fd, new_name, cancel=cancel)
        if cancel is not None and cancel.is_set():
            raise PartialMoveError(errno.ECANCELED, "move cancelled; both copy and source were kept", name)
        if not _unchanged(before, after) or not _unchanged(entry(src.fd, name), before):
            raise PartialMoveError(errno.ESTALE, "it changed while being moved; the copy and source were kept", name)
        os.unlink(name, dir_fd=src.fd)
    else:
        raise OSError(errno.EINVAL, "only files, folders, and links can be moved to another drive", name)


@dataclass
class _CopiedTree:
    name: str
    st: os.stat_result
    files: list[tuple[str, os.stat_result]] = field(default_factory=list)
    links: list[tuple[str, os.stat_result, str]] = field(default_factory=list)
    subdirs: list["_CopiedTree"] = field(default_factory=list)
    incomplete: bool = False


def _move_dir_exdev(
    src_parent_fd: int,
    name: str,
    st: os.stat_result,
    dst_parent_fd: int,
    new_name: str,
    *,
    cancel: threading.Event | None = None,
) -> None:
    """Verified cross-volume directory copy followed by verified bottom-up removal (REL-01)."""
    tree = _copy_dir_tree(src_parent_fd, name, st, dst_parent_fd, new_name, cancel=cancel)
    if cancel is not None and cancel.is_set():
        raise PartialMoveError(errno.ECANCELED, "move cancelled during copy; source was kept intact", name)
    retained = _prune_verified_tree(src_parent_fd, tree, cancel=cancel)
    if tree.incomplete or retained:
        raise PartialMoveError(
            errno.ESTALE,
            "folder contents changed while being copied to another drive; the copy was created and unverified source items were kept",
            name,
        )


def _copy_dir_tree(
    src_parent_fd: int,
    name: str,
    expected_st: os.stat_result,
    dst_parent_fd: int,
    new_name: str,
    *,
    cancel: threading.Event | None = None,
) -> _CopiedTree:
    sfd = os.open(name, _DIR, dir_fd=src_parent_fd)
    try:
        held = os.fstat(sfd)
        if not _same(held, expected_st):
            raise OSError(errno.ESTALE, "it changed while being moved", name)
        os.mkdir(new_name, 0o700, dir_fd=dst_parent_fd)
        dfd = os.open(new_name, _DIR, dir_fd=dst_parent_fd)
        try:
            record = _CopiedTree(name=name, st=held)
            for child in os.listdir(sfd):
                if cancel is not None and cancel.is_set():
                    record.incomplete = True
                    return record
                cst = entry(sfd, child)
                if cst is None:
                    record.incomplete = True
                    continue
                if stat.S_ISDIR(cst.st_mode):
                    sub = _copy_dir_tree(sfd, child, cst, dfd, child, cancel=cancel)
                    record.subdirs.append(sub)
                    if sub.incomplete:
                        record.incomplete = True
                elif stat.S_ISLNK(cst.st_mode):
                    target_link = os.readlink(child, dir_fd=sfd)
                    os.symlink(target_link, child, dir_fd=dfd)
                    record.links.append((child, cst, target_link))
                elif stat.S_ISREG(cst.st_mode):
                    before, after = _copy_file(sfd, child, dfd, child, cancel=cancel)
                    if _unchanged(before, after):
                        record.files.append((child, before))
                    else:
                        # File was mutated mid-copy: keep it in source so no writes are lost.
                        record.incomplete = True
                else:
                    raise OSError(errno.EINVAL, "only files, folders, and links can be moved to another drive", child)
            os.fchmod(dfd, stat.S_IMODE(held.st_mode))
            os.utime(dfd, ns=(held.st_atime_ns, held.st_mtime_ns))
            return record
        finally:
            os.close(dfd)
    finally:
        os.close(sfd)


def _prune_verified_tree(
    src_parent_fd: int,
    tree: _CopiedTree,
    *,
    cancel: threading.Event | None = None,
) -> bool:
    """Remove only entries proven unchanged since copy; returns True if anything was retained."""
    if cancel is not None and cancel.is_set():
        return True
    if not _same(entry(src_parent_fd, tree.name), tree.st):
        return True
    sfd = os.open(tree.name, _DIR, dir_fd=src_parent_fd)
    retained = tree.incomplete
    try:
        if not _same(os.fstat(sfd), tree.st):
            return True
        for sub in tree.subdirs:
            if _prune_verified_tree(sfd, sub, cancel=cancel):
                retained = True
        for fname, copied_st in tree.files:
            if cancel is not None and cancel.is_set():
                retained = True
                break
            now_st = entry(sfd, fname)
            if _unchanged(now_st, copied_st):
                with suppress(FileNotFoundError):
                    os.unlink(fname, dir_fd=sfd)
            else:
                retained = True
        for lname, copied_st, copied_target in tree.links:
            if cancel is not None and cancel.is_set():
                retained = True
                break
            now_st = entry(sfd, lname)
            if _unchanged(now_st, copied_st):
                try:
                    if os.readlink(lname, dir_fd=sfd) == copied_target:
                        os.unlink(lname, dir_fd=sfd)
                    else:
                        retained = True
                except OSError:
                    retained = True
            else:
                retained = True
        if os.listdir(sfd):
            # A concurrent writer added a new child after enumeration: keep the directory and child intact.
            retained = True
    finally:
        os.close(sfd)
    if retained:
        return True
    try:
        os.rmdir(tree.name, dir_fd=src_parent_fd)
    except OSError as e:
        if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return True
        raise
    return False


def _same(a: os.stat_result | None, b: os.stat_result | None) -> bool:
    return a is not None and b is not None and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _unchanged(a: os.stat_result | None, b: os.stat_result | None) -> bool:
    return (
        a is not None
        and b is not None
        and (a.st_dev, a.st_ino, a.st_size, a.st_mtime_ns, a.st_ctime_ns)
        == (b.st_dev, b.st_ino, b.st_size, b.st_mtime_ns, b.st_ctime_ns)
    )


def _copy_file(
    src_fd: int,
    name: str,
    dst_fd: int,
    new_name: str,
    *,
    cancel: threading.Event | None = None,
) -> tuple[os.stat_result, os.stat_result]:
    """Copy a file between held folders, returning `(before_stat, after_stat)` to detect in-place writes."""
    with os.fdopen(os.open(name, _FILE, dir_fd=src_fd), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", name)
        out = os.open(new_name, _NEW, 0o600, dir_fd=dst_fd)
        try:
            with os.fdopen(out, "wb") as target:
                while chunk := source.read(_CHUNK):
                    if cancel is not None and cancel.is_set():
                        raise OSError(errno.ECANCELED, "move cancelled during copy", name)
                    target.write(chunk)
                os.fchmod(target.fileno(), stat.S_IMODE(before.st_mode))
                os.utime(target.fileno(), ns=(before.st_atime_ns, before.st_mtime_ns))
        except BaseException:
            with suppress(OSError):
                os.unlink(new_name, dir_fd=dst_fd)
            raise
        after = os.fstat(source.fileno())
        return before, after
