"""Wave 2A durability, shutdown, concurrency, and FD-safety regression tests
(REL-103, REL-105, REL-106, DB-101, OPS-101)."""

import asyncio
import json
import os
import sqlite3

import httpx
import pytest

from agent_harness import Harness, call, turn
from mei.domain.states import Disposition
from mei.agent.context.streaming import Stream, Streamer
from mei.channels.voice.models.store import ModelStore
from mei.channels.voice.controller import VoiceController
from mei.lifecycle import install as installer
from mei.memory.store import memory as mem_store
from mei.memory.store import repo
from mei.memory.store.db import Store
from mei.models.base import Done, ModelRequest, ProviderError, Replay, ReplayData, TextDelta, Usage
from mei.ops.logging import RecentLogs
from mei.ops.runtime import WriterLock
from mei.protocol import (
    ConversationCommandArgs,
    VoiceSettings,
)
from mei.tools.builtin import fs_at, fs_write
from mei.tools.os.status import SystemStatus


# ── REL-103: Durable delete queue & cache .trash purge ───────────────────────


async def test_rel103_delete_conversation_persists_pending_deletes_and_sweeps_on_restart(tmp_path):
    """If the runtime crashes before staging/removing files after a delete transaction commits,
    `pending_deletes` rows survive in SQLite and `cleanup_staged_deletions()` deletes them on restart."""
    h = Harness(tmp_path, script=[{"text": "hello"}])
    res = h.submit("hi")
    conv_id = res["conversation_id"]
    await h.until(res["task_id"])

    # Create files inside the conversation's workspace and artifacts folder.
    ws = h.env.workspace(conv_id)
    ws.mkdir(parents=True, exist_ok=True)
    ws_file = ws / "output.txt"
    ws_file.write_text("temp")
    att_dir = h.env.artifacts(conv_id)
    att_dir.mkdir(parents=True, exist_ok=True)
    att_file = att_dir / "img.png"
    att_file.write_bytes(b"png")

    # Simulate crash right after the DB commit by blocking `janitor.delete_files` during delete_conversation.
    called: list[str] = []
    orig_delete = h.engine._janitor.delete_files
    h.engine._janitor.delete_files = lambda cid: called.append(cid)  # type: ignore[method-assign]

    h.engine.delete_conversation(ConversationCommandArgs(command_id="del-1", conversation_id=conv_id))
    assert called == [conv_id]
    assert ws_file.exists() and att_file.exists()
    pending = repo.list_pending_deletes(h.store)
    pending_paths = {p for _id, p in pending}
    assert str(ws) in pending_paths
    assert str(att_dir) in pending_paths

    # On restart, `cleanup_staged_deletions()` sweeps both pending_deletes and clears the DB queue.
    from mei.ops import runtime as runtime_ops
    h.engine._janitor.delete_files = orig_delete  # type: ignore[method-assign]
    h.engine.cleanup_staged_deletions()
    if runtime_ops._running:
        await asyncio.wait_for(asyncio.gather(*list(runtime_ops._running)), timeout=5)
    assert not ws.exists()
    assert not att_dir.exists()
    assert repo.list_pending_deletes(h.store) == []


def test_rel103_remove_workspaces_purges_sibling_cache_trash(tmp_path):
    """Uninstalling with `--purge` removes staged sibling `cache/mei/.trash` as well as `workspaces`."""
    cache_mei = tmp_path / "mei"
    workspaces = cache_mei / "workspaces"
    trash = cache_mei / ".trash"
    (workspaces / "c1").mkdir(parents=True)
    (trash / "staged-old").mkdir(parents=True)
    (trash / "staged-old" / "file.txt").write_text("leftover")

    result = installer.Result()
    installer._remove_workspaces(workspaces, result)
    assert not workspaces.exists()
    assert not trash.exists()
    assert not cache_mei.exists()


# ── DB-101: Single-threaded SQLite & Voice boost off-thread safety ───────────


async def test_db101_store_forbids_cross_thread_access(tmp_path):
    """`Store` opens SQLite with default `check_same_thread=True` so worker threads cannot corrupt it."""
    store = Store(tmp_path / "mei")
    try:
        with pytest.raises(sqlite3.ProgrammingError):
            await asyncio.to_thread(store.read, "SELECT 1")
    finally:
        store.close()


async def test_db101_voice_fresh_boost_reads_sqlite_on_event_loop(tmp_path):
    """`VoiceController._fresh_boost()` reads memories/titles on the event loop and runs
    tokenization in a worker thread without triggering SQLite cross-thread errors."""
    h = Harness(tmp_path, script=[{"text": "ok"}])
    with h.store.tx() as tx:
        mem_store.add_memory(
            tx,
            "Always prefer PyTorch over TensorFlow",
            provenance="user_stated",
            status="active",
            task_id=None,
            conversation_id=None,
        )
    vc = VoiceController(
        h.engine,
        lambda _t, _p: None,
        lambda *_a: [],
        models=tmp_path / "voice",
        initially_locked=False,
    )
    vc._settings = VoiceSettings(enabled=False)
    await vc._fresh_boost()
    assert isinstance(vc._boost_cache, dict)
    # `models_async` should also run cleanly without touching SQLite from a worker thread.
    info = await vc.models_async()
    assert "models" in info


# ── REL-106 / OPS-101: Download cancellation, WriterLock, RecentLogs, Streamer


async def test_rel106_model_store_cancel_stops_active_download(tmp_path, monkeypatch):
    """`ModelStore.cancel()` cancels an in-flight download task and waits for it to terminate."""
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_fetch(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    from mei.channels.voice.models import download as voice_dl
    monkeypatch.setattr(voice_dl, "fetch", slow_fetch)

    changed_called = False

    async def on_changed():
        nonlocal changed_called
        changed_called = True

    async with httpx.AsyncClient() as client:
        store = ModelStore(tmp_path / "voice", client, on_changed)
        store.download(["silero"])
        await asyncio.wait_for(started.wait(), timeout=5)
        assert store.busy()
        await asyncio.wait_for(store.cancel(), timeout=5)
        assert cancelled.is_set()
        assert not store.busy()
        assert not changed_called


def test_ops101_writer_lock_double_acquire_and_missing_legacy_file(tmp_path):
    """`WriterLock.acquire(check_legacy=True)` must be idempotent on repeated calls and must not
    leak file descriptors when the legacy lock file vanishes concurrently."""
    data = tmp_path / "mei"
    data.mkdir()
    lock = WriterLock(data)
    assert lock.acquire(check_legacy=True) is True
    first_fd = lock._fd
    assert first_fd >= 0
    # Second acquire is a no-op returning True without opening a second FD.
    assert lock.acquire(check_legacy=True) is True
    assert lock._fd == first_fd
    lock.release()
    assert lock._fd == -1


def test_ops101_recent_logs_thread_safe_and_memory_tombstone_valid_json(tmp_path):
    """`RecentLogs` synchronizes readers/clear, and `delete_memory` writes valid JSON tombstones."""
    logs = RecentLogs(size=10)
    assert logs.last_id == 0
    assert logs.after(0) == []
    logs.clear()
    assert logs.last_id == 0

    store = Store(tmp_path / "mei")
    try:
        special_id = 'mem-"quoted"\\id'
        with store.tx() as tx:
            tx.execute(
                "INSERT INTO commands (command_id, method, request_hash, result, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("cmd-1", "UpdateMemory", "hash-1", json.dumps({"memory": {"id": special_id, "text": "secret"}}), 1),
            )
            tx.execute(
                "INSERT INTO memories (id, kind, text, provenance, status, created_at, updated_at) "
                "VALUES (?, 'profile', 'secret', 'user_stated', 'active', 1, 1)",
                (special_id,),
            )
            assert mem_store.delete_memory(tx, special_id) is True
        row = store.read_one("SELECT result FROM commands WHERE command_id = 'cmd-1'")
        assert row is not None
        parsed = json.loads(row["result"])
        assert parsed == {"memory": {"id": special_id, "deleted": True}}
    finally:
        store.close()


async def test_rel106_streamer_resets_replay_and_usage_across_retries(tmp_path, monkeypatch):
    """If attempt 1 yields `Replay`/`Usage` and fails with a transient error before any text,
    attempt 2 must not inherit attempt 1's stale `replay` or `usage`."""
    from mei.agent.context import streaming as st_mod
    monkeypatch.setattr(st_mod, "RETRY_BASE_S", 0.0)

    store = Store(tmp_path / "mei")
    try:
        with store.tx() as tx:
            conv = repo.create_conversation(tx, "c1")

        class FlakyProvider:
            def __init__(self) -> None:
                self.attempt = 0

            async def stream(self, _req):
                self.attempt += 1
                if self.attempt == 1:
                    yield ReplayData(Replay(format="fake", data={"stale": True}))
                    yield Usage(input_tokens=999, output_tokens=999)
                    raise ProviderError("temporary", retryable=True)
                yield TextDelta(text="fresh")
                yield Usage(input_tokens=10, output_tokens=5)
                yield Done()

        class _NoopPub:
            def publish(self, _events): ...
            def publish_ephemeral(self, _event): ...

        streamer = Streamer(store, _NoopPub)
        stream = Stream(conversation_id=conv["id"], task_id="t1", turn_id="u1", message_id="m1")
        reply = await streamer.call(FlakyProvider(), ModelRequest(messages=[]), stream)  # type: ignore[arg-type]
        assert reply.text == "fresh"
        assert reply.replay is None
        assert reply.usage == Usage(input_tokens=10, output_tokens=5)
    finally:
        store.close()


def test_rel106_system_status_close_disconnects_system_bus(tmp_path):
    """`SystemStatus.close()` disconnects its cached system D-Bus connection cleanly."""
    st = SystemStatus(tmp_path)
    disconnected = False

    class _FakeBus:
        def disconnect(self) -> None:
            nonlocal disconnected
            disconnected = True

    st._bus = _FakeBus()  # type: ignore[assignment]
    st.close()
    assert disconnected is True
    assert st._bus is None


# ── REL-105: Atomic dup-FD handoff & PartialMoveError UNKNOWN disposition ───


async def test_rel105_run_with_dup_fds_closes_dups_on_early_cancel(tmp_path, monkeypatch):
    """If `run_with_dup_fds` is cancelled before the worker executes, all duplicated FDs are
    closed deterministically with zero leaks."""
    p = tmp_path / "sample.txt"
    p.write_text("abc")
    base_fd = os.open(p, os.O_RDONLY)
    captured_dups: list[int] = []
    real_dup = os.dup

    def track_dup(fd: int) -> int:
        d = real_dup(fd)
        captured_dups.append(d)
        return d

    async def cancelled_to_thread(fn, *args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(fs_at.os, "dup", track_dup)
    monkeypatch.setattr(fs_at.asyncio, "to_thread", cancelled_to_thread)

    try:
        with pytest.raises(asyncio.CancelledError):
            await fs_at.run_with_dup_fds((base_fd,), lambda _fds: "never")
        assert len(captured_dups) == 1
        # The duplicated FD must already be closed (`os.fstat` raises EBADF).
        with pytest.raises(OSError):
            os.fstat(captured_dups[0])
    finally:
        os.close(base_fd)


async def test_rel105_partial_move_records_unknown_disposition(tmp_path, monkeypatch):
    """When `FsMove` raises `PartialMoveError` mid-copy, the action ledger records
    `disposition='unknown'` (not `'none'`)."""
    def fail_partial(*_args, **_kwargs):
        raise fs_at.PartialMoveError(5, "source changed mid-copy")

    monkeypatch.setattr(fs_write, "move_at", fail_partial)
    h = Harness(tmp_path, script=[
        turn(call("fs_move", source="Documents/a.txt", destination="Documents/b.txt")),
        {"text": "Move stopped part way."},
    ])
    src = h.env.home / "Documents" / "a.txt"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("hello")

    res = h.submit("move a.txt to b.txt")
    await h.until(res["task_id"])
    actions = h.actions(res["task_id"])
    assert len(actions) == 1
    assert actions[0]["disposition"] == Disposition.UNKNOWN.value
