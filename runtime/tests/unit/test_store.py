import os
import sqlite3
import stat

import pytest

from mei.protocol import Config, ProtocolError, ProviderSettings
from mei.memory.store import repo
from mei.memory.store.db import Store, WriterLockHeld
from mei.memory.store.migrations import MIGRATIONS


def test_single_writer_lock(tmp_path):
    first = Store(tmp_path)
    with pytest.raises(WriterLockHeld):
        Store(tmp_path)
    first.close()
    Store(tmp_path).close()  # released when the holder goes away


def test_private_permissions(tmp_path):
    store = Store(tmp_path / "data")
    assert stat.S_IMODE(os.stat(tmp_path / "data").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    store.close()


def test_migrations_apply_once_and_reopen(tmp_path):
    Store(tmp_path).close()
    store = Store(tmp_path)
    assert store.read_one("SELECT value FROM meta WHERE key = 'schema_version'")["value"] == str(len(MIGRATIONS))
    store.close()


def test_a_stale_backup_from_a_failed_migration_does_not_block_startup(tmp_path, monkeypatch):
    from mei.memory.store import db as db_mod
    data = tmp_path / "it's here"  # a quote in the path must not break the backup statement
    last = len(MIGRATIONS)
    monkeypatch.setattr(db_mod, "MIGRATIONS", MIGRATIONS[:-1])  # as if the last migration had failed
    Store(data).close()
    monkeypatch.undo()
    stale = data / f"mei.db.pre-migration-{last}"
    stale.write_bytes(b"left over from an attempt that crashed")
    # A failing migration replaces the corrupt stale backup with a valid pre-migration snapshot and preserves it.
    monkeypatch.setattr(db_mod, "MIGRATIONS", [*MIGRATIONS[:-1], "NOT VALID SQL"])
    with pytest.raises(sqlite3.OperationalError):
        Store(data)
    backup = sqlite3.connect(stale)
    assert backup.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == str(last - 1)
    backup.close()
    # Retrying with the valid migration succeeds and retires the temporary backup cleanly.
    monkeypatch.undo()
    store = Store(data)
    assert store.read_one("SELECT value FROM meta WHERE key = 'schema_version'")["value"] == str(last)
    store.close()
    assert not stale.exists()


def test_the_agent_migration_keeps_existing_chats(tmp_path, monkeypatch):
    from mei.memory.store import db as db_mod
    monkeypatch.setattr(db_mod, "MIGRATIONS", MIGRATIONS[:2])
    old = Store(tmp_path)
    with old.tx() as tx:  # written the way the schema-2 runtime wrote them
        conv = repo.create_conversation(tx, "hi")
        for n, (role, content, thinking, meta) in enumerate([("user", "hello", None, "{}"),
                                                            ("assistant", "hi there", "t", '{"model": "m"}')], 1):
            tx.execute("INSERT INTO messages (id, conversation_id, task_id, ordinal, role, content, thinking, metadata, "
                       "created_at) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 0)", (f"m{n}", conv["id"], n, role, content,
                                                                            thinking, meta))
    old.close()
    monkeypatch.undo()
    store = Store(tmp_path)
    messages = repo.history(store, conv["id"])
    assert [(m["role"], m["content"], m["thinking"]) for m in messages] == [("user", "hello", None),
                                                                           ("assistant", "hi there", "t")]
    assert messages[1]["metadata"] == {"model": "m"}
    with store.tx() as tx:
        repo.add_message(tx, conv["id"], "tool", "result", action_id="a1")  # the new role is accepted
    store.close()


def test_memories_said_in_a_task_that_read_others_content_go_back_to_review(tmp_path, monkeypatch):
    """Migration 8 (decision 0041): word overlap made them user-stated; the person reviews them now."""
    from mei.memory.store import db as db_mod
    from mei.memory.store import memory as mem
    monkeypatch.setattr(db_mod, "MIGRATIONS", MIGRATIONS[:7])
    old = Store(tmp_path)
    ids = {}
    with old.tx() as tx:
        conv = repo.create_conversation(tx, "hi")
        for name, tainted in (("read", 1), ("clean", 0)):
            msg = repo.add_message(tx, conv["id"], "user", name)
            task = repo.create_task(tx, conv["id"], msg["id"], {"id": "p"})
            tx.execute("UPDATE tasks SET tainted = ? WHERE id = ?", (tainted, task["id"]))
            ids[name] = mem.add_memory(tx, f"Fact from the {name} task", provenance="user_stated", status="active",
                                       task_id=task["id"], conversation_id=conv["id"])["id"]
        ids["gone"] = mem.add_memory(tx, "Fact whose task is gone", provenance="user_stated", status="active",
                                     task_id="deleted-task", conversation_id=None)["id"]
    old.close()
    monkeypatch.undo()
    store = Store(tmp_path)
    rows = {r["id"]: (r["status"], r["provenance"]) for r in store.read("SELECT id, status, provenance FROM memories")}
    assert rows[ids["read"]] == ("pending_review", "untrusted")
    assert rows[ids["clean"]] == ("active", "user_stated") and rows[ids["gone"]] == ("active", "user_stated")
    store.close()


def test_new_epoch_each_open(tmp_path):
    a = Store(tmp_path)
    epoch_a = a.epoch
    a.close()
    b = Store(tmp_path)
    assert b.epoch != epoch_a
    b.close()


def test_events_get_one_global_increasing_seq(tmp_path):
    store = Store(tmp_path)
    with store.tx() as tx:
        c1 = repo.create_conversation(tx, "first")
        c2 = repo.create_conversation(tx, "second")
        repo.add_message(tx, c1["id"], "user", "hi")
        repo.add_message(tx, c2["id"], "user", "hello")
    seqs = [e.seq for e in tx.events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs) == 4
    assert [e.seq for e in repo.events_after(store, seqs[0], c1["id"])] == [seqs[2]]
    assert store.last_seq() == seqs[-1]
    store.close()


def test_rollback_publishes_and_keeps_nothing(tmp_path):
    store = Store(tmp_path)
    with pytest.raises(RuntimeError):
        with store.tx() as tx:
            repo.create_conversation(tx, "doomed")
            raise RuntimeError("boom")
    assert tx.events == []
    assert store.last_seq() == 0
    assert repo.list_conversations(store) == []
    store.close()


def test_config_compare_and_set(tmp_path):
    store = Store(tmp_path)
    cfg = Config(active="fake", providers={"fake": ProviderSettings()})
    with store.tx() as tx:
        assert repo.put_config(tx, 0, cfg) == 1
    with pytest.raises(ProtocolError) as err, store.tx() as tx:
        repo.put_config(tx, 0, cfg)
    assert err.value.name == "Conflict"
    assert repo.get_config(store) == (1, cfg)
    store.close()


def test_titles_are_short_and_single_line():
    assert repo.make_title("  hello\n  world ") == "hello world"
    long = repo.make_title("x" * 200)
    assert len(long) == repo.TITLE_CHARS and long.endswith("…")


def test_delete_conversation_removes_task_grant_events_including_legacy(tmp_path):
    from mei.memory.store import agent

    store = Store(tmp_path / "mei")
    with store.tx() as tx:
        conv = repo.create_conversation(tx, "secret work")
        msg = repo.add_message(tx, conv["id"], "user", "move file")
        task = repo.create_task(tx, conv["id"], msg["id"], {"id": "fake"})
        agent.create_grant(tx, task_id=task["id"], capability="fs.move", rules=[], description="secret folder",
                           approval_id=None)
        # Simulate a legacy pre-fix grant.created event written with conversation_id=NULL.
        tx.event("grant.created", {"grant": {"id": "legacy-g", "task_id": task["id"], "description": "old secret"}},
                 conversation_id=None, task_id=None, required=False)
        # Persistent grant (task_id=None) must be preserved.
        agent.create_grant(tx, task_id=None, capability="fs.move", rules=[], description="standing grant",
                           approval_id=None)
    with store.tx() as tx:
        repo.delete_conversation(tx, conv["id"])
    remaining = store.read("SELECT type, payload FROM events WHERE type = 'grant.created'")
    assert len(remaining) == 1
    assert "standing grant" in remaining[0]["payload"]
    assert "secret folder" not in remaining[0]["payload"] and "old secret" not in remaining[0]["payload"]
    store.close()


def test_update_action_rejects_unknown_columns_and_prune_journals_bounds_tables(tmp_path):
    from mei.domain.states import Execution
    from mei.memory.store import agent

    store = Store(tmp_path / "mei")
    with store.tx() as tx:
        conv = repo.create_conversation(tx, "c")
        msg = repo.add_message(tx, conv["id"], "user", "hi")
        task = repo.create_task(tx, conv["id"], msg["id"], {"id": "fake"})
        batch_id = agent.create_batch(tx, task, msg["id"], [{"id": "c1", "name": "fs_list", "arguments": "{}"}], 1)
        action = agent.batch_actions(tx, batch_id)[0]
        with pytest.raises(ValueError, match="invalid action column"):
            agent.update_action(tx, action["id"], Execution.AUTHORIZED, bogus_col="x")
        for i in range(10):
            tx.event("config.changed", {"revision": i})
            repo.record_command(tx, f"cmd-{i}", "Ping", f"h{i}", {"ok": True})
    with store.tx() as tx:
        repo.prune_journals(tx, max_events=4, max_commands=3)
    assert store.read_must("SELECT count(*) AS n FROM events")["n"] == 4
    assert store.read_must("SELECT count(*) AS n FROM commands")["n"] == 3
    store.close()
