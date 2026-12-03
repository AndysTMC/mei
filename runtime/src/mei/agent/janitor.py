"""Conversation disk cleanup, crash-safe `pending_deletes` sweeping, and retention enforcement.

Extracted from `Engine` so durable disk deletion staging (`.trash/` atomic rename + off-loop
`shutil.rmtree` + `pending_deletes` ledger retirement) and bounded journal/conversation retention
live in one focused collaborator (PERF-01, REL-03, REL-103).
"""

import asyncio
import contextlib
import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from mei.memory.store import repo
from mei.memory.store.db import Store, new_id, now_ms
from mei.ops.runtime import spawn
from mei.protocol import Envelope
from mei.tools.base import Env, backups_dir

log = logging.getLogger("mei.engine")


def _rmtree_paths(paths: list[Path]) -> None:
    """Recursively remove staged folders off the event loop (PERF-01)."""
    for folder in paths:
        try:
            if folder.is_symlink():
                folder.unlink()
            else:
                shutil.rmtree(folder)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("couldn't delete %s: %s", folder, e)


class ConversationJanitor:
    """Owns crash-safe conversation disk deletion, `.trash/` sweeping, and retention/journal pruning."""

    def __init__(self, store: Store, env: Env, publish: Callable[[list[Envelope]], None]) -> None:
        self._store = store
        self._env = env
        self._publish = publish

    def conversation_paths(self, conversation_id: str) -> tuple[tuple[Path, Path], ...]:
        """Return `(folder, sibling_trash_root)` pairs owned by `conversation_id`."""
        return (
            (backups_dir(self._env, conversation_id), self._env.data_dir / ".trash"),
            (self._env.artifacts(conversation_id), self._env.data_dir / ".trash"),
            (self._env.workspace(conversation_id), self._env.workspace("_").parent.parent / ".trash"),
        )

    def _trash_root_for(self, path: Path) -> Path:
        ws_root = self._env.workspace("_").parent.parent
        try:
            if path.resolve(strict=False).is_relative_to(ws_root.resolve(strict=False)):
                return ws_root / ".trash"
        except OSError:
            pass
        return self._env.data_dir / ".trash"

    def _stage_path(self, folder: Path, trash_root: Path, tag: str) -> Path | None:
        if not (folder.exists() or folder.is_symlink()):
            return None
        try:
            trash_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            target = trash_root / f"{folder.parent.name}-{tag}-{new_id()[:8]}"
            folder.rename(target)
            return target
        except FileNotFoundError:
            return None
        except OSError:
            return folder

    def _complete_pending(self, rows: list[tuple[int, Path]]) -> None:
        done_ids = [row_id for row_id, orig in rows if not (orig.exists() or orig.is_symlink())]
        if not done_ids:
            return
        try:
            with self._store.tx() as tx:
                repo.complete_pending_deletes(tx, done_ids)
        except Exception:  # store may already be closed during teardown
            log.debug("couldn't retire pending_deletes rows %s", done_ids, exc_info=True)

    def _run_cleanup(self, staged: list[Path], pending_rows: list[tuple[int, Path]]) -> None:
        async def _async_sweep() -> None:
            if staged:
                await asyncio.to_thread(_rmtree_paths, staged)
            self._complete_pending(pending_rows)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if staged:
                _rmtree_paths(staged)
            self._complete_pending(pending_rows)
        else:
            spawn(_async_sweep())

    def delete_files(self, conversation_id: str) -> None:
        """Stage a conversation's disk folders via atomic rename and remove them off the event loop (PERF-01, REL-103).

        Deletion paths must already be recorded in `pending_deletes` inside the SQLite transaction
        before staging, so a crash before staging still sweeps originals on the next startup.
        """
        staged: list[Path] = []
        path_set: set[str] = set()
        for folder, trash_root in self.conversation_paths(conversation_id):
            path_set.add(str(folder))
            target = self._stage_path(folder, trash_root, conversation_id)
            if target is not None:
                staged.append(target)
        pending_rows = [(rid, Path(p)) for rid, p in repo.list_pending_deletes(self._store) if p in path_set]
        if staged or pending_rows:
            self._run_cleanup(staged, pending_rows)

    def cleanup_staged_deletions(self) -> None:
        """Sweep durable `pending_deletes` rows and orphan `.trash/` entries left by a crash (PERF-01, REL-103)."""
        staged: list[Path] = []
        pending_rows: list[tuple[int, Path]] = []
        for row_id, raw_path in repo.list_pending_deletes(self._store):
            path = Path(raw_path)
            pending_rows.append((row_id, path))
            target = self._stage_path(path, self._trash_root_for(path), "pending")
            if target is not None:
                staged.append(target)
        trash_roots = (
            self._env.data_dir / ".trash",
            self._env.workspace("_").parent.parent / ".trash",
        )
        for root in trash_roots:
            if not root.is_dir():
                continue
            with contextlib.suppress(OSError):
                staged.extend(root.iterdir())
        if staged or pending_rows:
            self._run_cleanup(list(dict.fromkeys(staged)), pending_rows)

    def prune_journals(self, *, max_events: int | None = None, max_commands: int | None = None) -> tuple[int, int]:
        """Bound the append-only events and idempotency commands tables regardless of conversation retention (REL-03)."""
        kwargs: dict[str, int] = {}
        if max_events is not None:
            kwargs["max_events"] = max_events
        if max_commands is not None:
            kwargs["max_commands"] = max_commands
        with self._store.tx() as tx:
            return repo.prune_journals(tx, **kwargs)

    def apply_retention(self, now: int | None = None) -> int:
        """Delete stale conversations when configured and ALWAYS prune bounded event/command journals (REL-03).

        Conversations with a task still in progress are left for the next pass.
        """
        _revision, config = repo.get_config(self._store)
        days = config.privacy.conversation_retention_days
        deleted = 0
        if days is not None:
            if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > 36_500:
                log.warning("retention: ignoring invalid conversation_retention_days=%r", days)
            else:
                cutoff = (now if now is not None else now_ms()) - days * 86_400_000
                ids = repo.stale_conversation_ids(self._store, cutoff)
                for conv_id in ids:
                    with self._store.tx() as tx:
                        if repo.blocking_task(tx, conv_id) is not None:
                            continue
                        repo.delete_conversation(tx, conv_id)
                        repo.queue_pending_deletes(tx, [str(p) for p, _ in self.conversation_paths(conv_id)])
                    self._publish(tx.events)
                    self.delete_files(conv_id)
                    deleted += 1
        self.prune_journals()
        self.cleanup_staged_deletions()
        if deleted:
            self._store.retire_migration_backups()
            log.info("retention: deleted %d conversation%s older than %d days", deleted, "s" if deleted != 1 else "", days)
        return deleted
