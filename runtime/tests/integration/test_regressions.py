"""Targeted regression tests for bugs found and fixed in the codebase audit."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import numpy as np
from agent_harness import call, fake_factory, make_world, put, turn
from evals.driver import Driver
from evals.world import World

from mei.tools.base import ActionContext, Effects
from mei.tools.builtin.checks import run_check
from mei.tools.builtin.fs_write import FsMove, FsTrash, MoveParams, TrashParams
from mei.tools.builtin.memory import HistoryParams, HistorySearch
from mei.tools.builtin.meta import CheckSpec
from mei.agent.context.memories import StoreMemory
from mei.agent.runner.recovery import reconcile
from mei.domain.states import Disposition, Execution, TaskState
from mei.tools.os.watch import SecretWatch
from mei.ops.logging import RECENT
from mei.guardrails.engine import PRESETS, Facts, Grant, GrantRule, Subject, evaluate
from mei.guardrails.path_rules import PathRules
from mei.protocol import Envelope, ProviderConfig
from mei.models.transport import http as http_stream
from mei.models.base import ChatTurn, ModelRequest, TextDelta, ToolCall
from mei.models.providers.ollama import OllamaProvider
from mei.models.providers.openai_chat import OpenAIChatProvider
from mei.models.providers.openai_normalize import _EmbeddedReasoningStream
from mei.memory.store import agent, memory, repo
from mei.memory.store.db import Store
from mei.channels.voice.worker.remote import CoreTranscription
from mei.channels.voice.text.replies import Replies
from mei.channels.voice.text.replies import Sentences

S = TaskState
E = Execution


# ── Phase 1: Core, Policy, Store & IPC ───────────────────────────────────────


async def test_steering_during_handoff_settles_started_action_cleanly(tmp_path):
    """Steering a task paused on a handoff must settle its STARTED action to CANCELLED without looping."""
    world = World(tmp_path / "world")
    world.show_window("Sign In", "app.desktop", "Browser", [
        {"id": "e1", "role": "password text", "name": "Password", "actions": ["set_text"]},
    ])
    script = [
        turn(call("desktop_observe", window="Sign In")),
        turn(call("desktop_act", snapshot="s1", action="set_text", element="e1", text="hunter2")),
        turn(text="Got it, switching plan."),
    ]
    d = Driver(tmp_path / "mei", world.env, fake_factory,
               ProviderConfig(id="fake", options={"delay_ms": 0, "chunk_chars": 50, "script": script}),
               computer=True)
    try:
        sub = d.submit("Sign in to Browser")
        tid = sub["task_id"]
        assert await d.until(tid) == S.WAITING_INPUT
        d.submit("Never mind, do something else", conversation_id=sub["conversation_id"])
        assert await d.until(tid) == S.COMPLETED
        acts = agent.task_actions(d.store, tid)
        assert any(a["tool"] == "desktop_act" and a["execution"] == E.CANCELLED for a in acts)
    finally:
        d.store.close()


def test_persistent_grant_never_shadows_task_grant():
    """A persistent grant (disallowed for loses_data) must not block matching a task-scoped grant."""
    home = Path("/home/u")
    rules = PathRules(home, {"DOCUMENTS": home / "Documents"}, [])
    facts = Facts(
        capability="fs.delete",
        meta=False,
        effects=Effects(mutates="local", loses_data=True),
        subjects=(Subject(kind="path", value=str(home / "Documents/a.txt"), access="write", provenance="user"),),
        tainted=False,
    )
    rule = GrantRule(kind="path", access="write", value=str(home / "Documents"), tree=True)
    persistent = Grant(id="g-persist", capability="fs.delete", rules=(rule,), task_id=None)
    task_grant = Grant(id="g-task", capability="fs.delete", rules=(rule,), task_id="t1")
    decision = evaluate(facts, PRESETS["balanced"], [persistent, task_grant], rules, home)
    assert decision.decision == "allow"
    assert decision.grant_id == "g-task"


def test_secrets_under_detects_denied_file_symlink(tmp_path):
    """secrets_under() must flag files that resolve to denied paths, not just directories."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    secret = home / ".ssh" / "id_ed25519"
    secret.write_text("SECRET")
    docs = home / "Documents"
    docs.mkdir()
    (docs / "key.txt").symlink_to(secret)
    rules = PathRules(home, {"DOCUMENTS": docs}, [])
    found, _complete = rules.secrets_under(docs)
    assert any(p.name == "key.txt" for p in found)


def test_episodes_fts_stays_in_sync_after_summary_update(tmp_path):
    """Migration 9 trigger must update episodes_fts whenever an episode summary is updated."""
    store = Store(tmp_path / "mei.db")
    try:
        with store.tx() as tx:
            conv = repo.create_conversation(tx, "t")
            task = repo.create_task(tx, conv["id"], "t", {"id": "fake"})
            memory.add_episode(tx, task["id"], conv["id"], "moved alpha invoices")
        assert len(memory.episodes(store, "alpha")) == 1
        with store.tx() as tx:
            memory.add_episode(tx, task["id"], conv["id"], "archived zebra receipts")
        assert len(memory.episodes(store, "zebra")) == 1
        assert len(memory.episodes(store, "alpha")) == 0
    finally:
        store.close()


def test_recovery_marks_prior_epoch_on_waiting_resource_approved_actions(tmp_path):
    """One-time approvals on WAITING_RESOURCE/INTERRUPTED tasks expire across restarts."""
    store = Store(tmp_path / "mei.db")
    try:
        with store.tx() as tx:
            conv = repo.create_conversation(tx, "t")
            task = repo.create_task(tx, conv["id"], "t", {"id": "fake"})
            tx.execute("UPDATE tasks SET state = ? WHERE id = ?", (S.WAITING_RESOURCE, task["id"]))
            batch_id = agent.create_batch(tx, task, "m1", [{"id": "c1", "name": "fs.move", "arguments": "{}"}], 0)
            act_id = agent.batch_actions(tx, batch_id)[0]["id"]
            tx.execute("UPDATE actions SET execution = ?, approval_id = 'app1', epoch = '' WHERE id = ?",
                       (E.AUTHORIZED, act_id))
        with store.tx() as tx:
            reconcile(tx, store.epoch)
        act = store.read_one("SELECT epoch FROM actions WHERE id = ?", (act_id,))
        assert act is not None and act["epoch"] == "prior"
    finally:
        store.close()


def test_store_memory_escapes_like_wildcards_and_handles_missing_archive(tmp_path):
    store = Store(tmp_path / "mei.db")
    try:
        with store.tx() as tx:
            saved = memory.add_memory(tx, "uses linen paper", provenance="user_stated", status="active",
                                      task_id=None, conversation_id=None)
        mem = StoreMemory(store, lambda _e: None)
        assert mem.get("%%%%%%%%") is None
        assert mem.get("________") is None
        found = mem.get(saved["id"][:8])
        assert found is not None and found["id"] == saved["id"]
        assert mem.archive("does-not-exist") is None
    finally:
        store.close()


def test_recent_logs_last_id_preserved():
    assert isinstance(RECENT.last_id, int)
    assert RECENT.last_id >= 0


# ── Phase 2: Voice ───────────────────────────────────────────────────────────


def test_voice_replies_ends_on_input_requested():
    said: list[str] = []
    ended = 0

    def end() -> None:
        nonlocal ended
        ended += 1

    replies = Replies(AsyncMock(), say=said.extend, end=end)
    replies.follow("t1")
    replies.delta(Envelope(v=2, type="message.delta", event_id="e0", epoch="ep", at="",
                           required=False, seq=None, conversation_id="c1", task_id="t1",
                           payload={"text": "First sentence. Still going"}))
    replies.publish(Envelope(v=2, type="input.requested", event_id="e1", epoch="ep", at="",
                             required=False, seq=1, conversation_id="c1", task_id="t1",
                             payload={"request": {"spec": {"question": "Which one?"}}}))
    assert said == ["First sentence.", "Still going", "Which one?"]
    assert ended == 1


def test_speakable_does_not_slice_incomplete_markdown_link():
    q = Sentences()
    assert q.feed("See [the guide](https://example.com/a.") == []
    assert q.feed("html) for details. Next!") == ["See the guide for details."]
    assert q.flush() == ["Next!"]


async def test_core_transcription_rejects_trailing_silence():
    local = AsyncMock()
    t = CoreTranscription(AsyncMock(), local)
    speech = np.ones(160, dtype=np.float32) * 0.5
    silence = np.zeros(160, dtype=np.float32)
    await t.accept(speech)
    await t.accept_tail(silence)
    assert len(t._audio) == 1
    assert local.accept.call_count == 2


# ── Phase 3: Desktop, Capabilities & Providers ───────────────────────────────


def test_secret_watch_does_not_follow_newly_created_symlink_dir(tmp_path):
    watched = tmp_path / "watched"
    outside = tmp_path / "outside"
    watched.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("nope")
    fd = os.open(watched, os.O_RDONLY | os.O_DIRECTORY)
    w = SecretWatch([(watched, fd)], lambda _p: False, frozenset())
    try:
        link = watched / "sublink"
        link.symlink_to(outside)
        w._add_tree(str(link), link, new=True)
        assert link not in w._dirs.values()
    finally:
        w.close()
        os.close(fd)


async def test_fs_move_probe_with_existing_target_dir_and_broken_symlink(tmp_path):
    env = make_world(tmp_path)
    src = put(env, "~/Downloads/report.txt", "hello")
    dst_dir = env.path("~/Documents")
    ctx = ActionContext(env=env, action_id="a1", conversation_id="c1", task_id="t1")
    cap = FsMove()
    params = MoveParams(source=str(src), destination=str(dst_dir))
    assert await cap.probe(params, ctx) == Disposition.NONE

    broken = env.path("~/Downloads/dangling")
    broken.symlink_to(env.path("~/Downloads/missing-target"))
    move_res = await cap.run(MoveParams(source=str(broken), destination=str(dst_dir)), ctx)
    assert move_res.ok
    moved_link = dst_dir / "dangling"
    assert moved_link.is_symlink()

    trash = FsTrash()
    trash_res = await trash.run(TrashParams(path=str(moved_link)), ctx)
    assert trash_res.ok
    assert not moved_link.exists() and not moved_link.is_symlink()


async def test_dir_contains_excludes_denied_and_sensitive_entries(tmp_path):
    env = make_world(tmp_path)
    docs = env.path("~/Documents")
    put(env, "~/Documents/ok.txt", "ok")
    put(env, "~/Documents/.env", "SECRET=1")
    res = await run_check(CheckSpec(type="dir_contains", path=str(docs), glob="*", count=1), env)
    assert res.status == "passed"


async def test_history_search_has_history_data_class(tmp_path):
    env = make_world(tmp_path)
    store = Store(tmp_path / "mei.db")
    try:
        env.memory = StoreMemory(store, lambda _e: None)
        cap = HistorySearch()
        ctx = ActionContext(env=env, action_id="a1", conversation_id="c1", task_id="t1")
        res = await cap.run(HistoryParams(query="invoices"), ctx)
        assert res.data_class == "history"
        assert res.trust == "untrusted"
    finally:
        store.close()


async def test_provider_error_scrubs_secret_before_truncation():
    secret = "sk-ant-api03-supersecretvalue123456"
    body = ("x" * 280 + f" api_key={secret} tail").encode()
    resp = httpx.Response(500, content=body, request=httpx.Request("POST", "https://api.example.test/v1/chat"))
    err = await http_stream._http_error("Test", resp, {"Authorization": f"Bearer {secret}"})
    assert secret not in str(err)


def test_embedded_reasoning_flush_returns_buffered_thinking():
    s = _EmbeddedReasoningStream()
    text1, think1 = s.feed("<think>step 1</thi")
    assert text1 == "" and think1 == "step 1"
    text2, think2 = s.flush()
    assert text2 == "" and think2 == "</thi"


def test_openai_chat_merges_tool_image_with_following_user_turn():
    p = OpenAIChatProvider(AsyncMock(), label="OpenAI", url="https://api.example.test/v1", model="gpt-4o")
    turns = [
        ChatTurn(role="system", content="sys"),
        ChatTurn(role="user", content="look"),
        ChatTurn(role="assistant", content="", tool_calls=(ToolCall(id="c1", name="computer_look", arguments="{}"),)),
        ChatTurn(role="tool", content="saw window", tool_call_id="c1", name="computer_look",
                 images=("iVBORw0KGgo=",)),
        ChatTurn(role="user", content="now click ok"),
    ]
    msgs = p._messages(turns)
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user", "assistant", "tool", "user"]
    parts = msgs[-1]["content"]
    assert any(part.get("type") == "image_url" for part in parts)
    assert any(part.get("type") == "text" and "now click ok" in part.get("text", "") for part in parts)


async def test_ollama_retries_without_think_on_400():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen.append(body)
        if "think" in body:
            return httpx.Response(400, json={"error": "model does not support thinking"})
        payload = json.dumps({"message": {"role": "assistant", "content": "hi"}, "done": True}) + "\n"
        return httpx.Response(200, content=payload.encode())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = OllamaProvider(client, label="Ollama", url="http://ollama.test", model="qwen3:8b")
        req = ModelRequest(messages=[ChatTurn(role="system", content="sys"), ChatTurn(role="user", content="hi")])
        chunks = [c async for c in p.stream(req)]
    assert len(seen) == 2
    assert "think" in seen[0] and "think" not in seen[1]
    assert any(isinstance(c, TextDelta) and c.text == "hi" for c in chunks)


# ── Remediation Streams A–H Regressions ──────────────────────────────────────


class _NullPub:
    def publish(self, _events):
        pass

    def publish_ephemeral(self, _event):
        pass


def test_ollama_cloud_models_classified_as_cloud():
    """R2-01: Ollama :cloud / -cloud models run remotely and must count as cloud."""
    from mei.agent.context.assembler import is_cloud

    assert not is_cloud(ProviderConfig(id="ollama", model="gemma4:latest"))
    assert is_cloud(ProviderConfig(id="ollama", model="gemma4:cloud"))
    assert is_cloud(ProviderConfig(id="ollama", model="qwen3-cloud"))
    assert is_cloud(ProviderConfig(id="ollama", model="deepseek-v3.2:671b-cloud"))


def test_legacy_local_reply_kept_off_cloud_in_history_and_search(tmp_path):
    """R2-04: Imported local-model replies (task_id IS NULL) must not leak to cloud models."""
    import datetime
    from mei.tools.registry import Registry
    from mei.agent.context import assembler as context
    from mei.protocol import Privacy

    env = make_world(tmp_path)
    store = Store(tmp_path / "mei.db")
    try:
        with store.tx() as tx:
            conv = repo.create_conversation(tx, "legacy")
            repo.add_message(tx, conv["id"], "user", "What is in my notes?")
            local_msg = repo.add_message(
                tx, conv["id"], "assistant", "SUPER_PRIVATE_LOCAL_FACT",
                metadata={"providerId": "ollama", "model": "qwen3:8b"},
            )
            unknown_msg = repo.add_message(
                tx, conv["id"], "assistant", "UNKNOWN_ORIGIN_FACT",
                metadata={},
            )
            ask = repo.add_message(tx, conv["id"], "user", "Summarize")
            task = repo.create_task(tx, conv["id"], ask["id"], {"id": "openai", "model": "gpt-5"})
        inputs = context.Inputs(
            store=store, env=env, registry=Registry([]), privacy=Privacy(),
            provider=ProviderConfig(id="openai", model="gpt-5"),
            now=datetime.datetime.now(datetime.timezone.utc),
        )
        req = context.build(inputs, repo.task(store, task["id"]))
        body = "\n".join(m.content for m in req.messages)
        assert "SUPER_PRIVATE_LOCAL_FACT" not in body
        assert "UNKNOWN_ORIGIN_FACT" not in body
        assert context.LOCAL_REPLY in body
        assert context.messages_ran_locally(store, [local_msg["id"]])
        assert context.messages_ran_locally(store, [unknown_msg["id"]])
        assert not context._may_send(
            inputs,
            {"capability": "history.search", "resources": "[]", "effects": "{}", "approval_id": None, "task_id": task["id"]},
            {"from_tasks": [], "from_messages": [local_msg["id"]], "data_class": "history"},
        )
    finally:
        store.close()


def test_approval_card_respects_cloud_files_never_and_screen_disclosure(tmp_path):
    """R2-13: Card disclosure must not falsely claim file contents leave when cloud_files='never'."""
    from mei.tools.builtin.fs_read import FsReadText
    from mei.agent.context.decide import Proposal, card
    from mei.guardrails.engine import Decision

    env = make_world(tmp_path)
    p_file = Proposal(
        cap=FsReadText(), params=object(), canonical="{}", params_hash="h1",
        effects=Effects(mutates="none"),
        subjects=(Subject(kind="path", value=str(tmp_path / "a.txt"), access="read", provenance="model"),),
        description="Read a.txt",
        content=(str(tmp_path / "a.txt"),),
    )
    decision = Decision("ask", "read_file", "not named by user", scopes=("once",))
    c_never = card(env, p_file, decision, why="", read_from=[], provider_label="OpenAI", cloud=True, cloud_files="never")
    assert not any("sent to OpenAI" in e for e in c_never["effects"])
    c_pointed = card(env, p_file, decision, why="", read_from=[], provider_label="OpenAI", cloud=True, cloud_files="pointed")
    assert any("What it reads is sent to OpenAI" in e for e in c_pointed["effects"])

    p_screen = Proposal(
        cap=FsReadText(), params=object(), canonical="{}", params_hash="h2",
        effects=Effects(mutates="none", disclosure="off_machine"),
        subjects=(Subject(kind="screen", value="Firefox", access="read", provenance="user"),),
        description="Look at Firefox",
        content=("screen:Firefox",),
    )
    c_screen = card(env, p_screen, decision, why="", read_from=[], provider_label="OpenAI", cloud=True, cloud_files="never")
    assert any("What it sees on your screen is sent to OpenAI" in e for e in c_screen["effects"])


async def test_detached_notifications_do_not_expose_conversation_title():
    """R2-24: System notifications use generic copy, never conversation titles."""
    import asyncio
    from mei.channels.dbus.notices import Notices

    sent: list[tuple[str, str]] = []

    class FakeNotifier:
        async def notify(self, title: str, body: str) -> None:
            sent.append((title, body))

    notices = Notices(FakeNotifier())
    ev = Envelope(
        v=2, type="approval.requested", event_id="e1", epoch="ep", at="",
        required=True, seq=1, conversation_id="c1", task_id="t1", payload={},
    )
    notices.on_events([ev], shell_attached=False)
    await asyncio.sleep(0)
    assert len(sent) == 1
    assert "Sensitive Medical Diagnosis Title" not in sent[0][0]
    assert "Sensitive Medical Diagnosis Title" not in sent[0][1]


def test_invalid_retention_rejected_and_legacy_db_sanitized(tmp_path):
    """R2-03: Negative or zero retention must be rejected and never wipe recent conversations."""
    import msgspec
    from mei.agent.engine import Engine
    from mei.protocol import Config, Privacy, ProtocolError, UpdateConfigArgs

    store = Store(tmp_path / "mei.db")
    try:
        try:
            msgspec.convert({"conversation_retention_days": -5}, Privacy)
            raise AssertionError("negative retention should fail validation")
        except msgspec.ValidationError:
            pass

        with store.tx() as tx:
            conv = repo.create_conversation(tx, "keep me")
            tx.execute(
                "UPDATE config SET document = ? WHERE id = 1",
                (json.dumps({"privacy": {"conversation_retention_days": -10}}),),
            )
        _rev, cfg = repo.get_config(store)
        assert cfg.privacy.conversation_retention_days is None

        eng = Engine(store, _NullPub(), fake_factory, env=make_world(tmp_path))
        eng.apply_retention()
        assert repo.get_conversation(store, conv["id"]) is not None

        rev, _ = repo.get_config(store)
        bad_cfg = Config()
        bad_cfg.privacy.conversation_retention_days = 0
        try:
            eng.update_config(UpdateConfigArgs(revision=rev, config=bad_cfg))
            raise AssertionError("zero retention should be rejected")
        except ProtocolError as err:
            assert err.name == "InvalidArgument"
    finally:
        store.close()


def test_deleted_legacy_chat_never_resurrects_on_reimport(tmp_path):
    """R2-14: Deleting a legacy chat persists its opaque ID so later chats.json updates skip it."""
    from mei.lifecycle.legacy import Report, import_chats

    store = Store(tmp_path / "mei.db")
    chats = tmp_path / "chats.json"
    chats.write_text(json.dumps([
        {"id": "old-1", "title": "Secret", "messages": [{"role": "user", "content": "hi"}]},
        {"id": "old-2", "title": "Keep", "messages": [{"role": "user", "content": "yo"}]},
    ]))
    try:
        r1 = Report()
        import_chats(store, chats, r1)
        assert r1.conversations == 2
        with store.tx() as tx:
            repo.delete_conversation(tx, "legacy-old-1")
        # chats.json changes later (new chat added): deleted legacy-old-1 must NOT return.
        chats.write_text(json.dumps([
            {"id": "old-1", "title": "Secret", "messages": [{"role": "user", "content": "hi"}]},
            {"id": "old-2", "title": "Keep", "messages": [{"role": "user", "content": "yo"}]},
            {"id": "old-3", "title": "New", "messages": [{"role": "user", "content": "hey"}]},
        ]))
        r2 = Report()
        import_chats(store, chats, r2)
        assert r2.conversations == 1
        assert repo.get_conversation(store, "legacy-old-1") is None
        assert repo.get_conversation(store, "legacy-old-3") is not None
    finally:
        store.close()


def test_forget_memory_scrubs_events_and_command_cache(tmp_path):
    """RT-02: Deleting a memory must erase its text from events and cached UpdateMemory results."""
    from mei.agent.engine import Engine
    from mei.protocol import ForgetMemoryArgs, MemoryPatch, UpdateMemoryArgs

    store = Store(tmp_path / "mei.db")
    try:
        eng = Engine(store, _NullPub(), fake_factory, env=make_world(tmp_path))
        with store.tx() as tx:
            saved = memory.add_memory(tx, "prefers linen stationery alpha", provenance="user_stated", status="active",
                                      task_id=None, conversation_id=None)
        eng.update_memory(UpdateMemoryArgs(
            command_id="cmd-upd-1", memory_id=saved["id"], patch=MemoryPatch(text="prefers linen stationery beta"),
        ), from_shell=True)
        eng.forget_memory(ForgetMemoryArgs(command_id="cmd-del-1", memory_id=saved["id"]))

        events_text = json.dumps([dict(r) for r in store.read("SELECT payload FROM events")])
        commands_text = json.dumps([dict(r) for r in store.read("SELECT result FROM commands")])
        assert "prefers linen stationery alpha" not in events_text
        assert "prefers linen stationery beta" not in events_text
        assert "prefers linen stationery beta" not in commands_text
    finally:
        store.close()


def test_recovery_marks_null_epoch_approvals_as_prior(tmp_path):
    """RT-04: SQL three-valued logic must not skip actions with NULL epoch during recovery."""
    store = Store(tmp_path / "mei.db")
    try:
        with store.tx() as tx:
            conv = repo.create_conversation(tx, "t")
            task = repo.create_task(tx, conv["id"], "t", {"id": "fake"})
            tx.execute("UPDATE tasks SET state = ? WHERE id = ?", (S.WAITING_RESOURCE, task["id"]))
            batch_id = agent.create_batch(tx, task, "m1", [{"id": "c1", "name": "fs.move", "arguments": "{}"}], 0)
            act_id = agent.batch_actions(tx, batch_id)[0]["id"]
            tx.execute("UPDATE actions SET execution = ?, approval_id = 'app1', epoch = NULL WHERE id = ?",
                       (E.AUTHORIZED, act_id))
        with store.tx() as tx:
            reconcile(tx, store.epoch)
        act = store.read_one("SELECT epoch FROM actions WHERE id = ?", (act_id,))
        assert act is not None and act["epoch"] == "prior"
    finally:
        store.close()


async def test_fs_edit_rejects_oversized_output_before_backup_or_write(tmp_path):
    """FS-01: FsEdit must bound expanded replacement size before creating backups or writing."""
    from mei.tools.base import CapabilityError
    from mei.tools.builtin.fs_write import MAX_EDIT_BYTES, EditParams, FsEdit

    env = make_world(tmp_path)
    target = put(env, "~/Documents/expand.txt", "a" * 1000)
    cap = FsEdit()
    ctx = ActionContext(env=env, action_id="a1", conversation_id="c1", task_id="t1")
    huge = "x" * (MAX_EDIT_BYTES // 100 + 200)
    try:
        await cap.run(EditParams(path=str(target), old="a", new=huge, count=1000), ctx)
        raise AssertionError("oversized expansion should fail")
    except CapabilityError as err:
        assert err.error_class == "invalid"
    assert target.read_text() == "a" * 1000


def test_voice_jail_mounts_never_expose_root_or_home(tmp_path):
    """VC-01: System Python with base_prefix=/usr must never bind / or user home into the jail."""
    from mei.channels.voice.jail import _safe_jail_mounts

    fake_home = tmp_path / "home" / "alice"
    fake_venv = fake_home / ".local" / "venv"
    fake_code = fake_venv / "lib" / "site-packages"
    fake_code.mkdir(parents=True)
    binds, symlinks = _safe_jail_mounts(Path("/usr"), fake_venv, fake_code, Path("/usr/bin/python3"), home=fake_home)
    assert Path("/") not in binds
    assert fake_home not in binds
    assert fake_home.parent not in binds
    assert binds == [fake_venv.resolve()]
    assert symlinks == []


def test_tree_find_frame_rejects_ambiguous_duplicate_titles():
    """R2-05: Duplicate titles without unique geometry must raise ambiguous instead of picking first."""
    import subprocess
    import mei

    src_root = str(Path(mei.__file__).resolve().parent.parent)
    probe = (
        "from types import SimpleNamespace\n"
        "from mei.tools.computer.worker import tree\n"
        "class S:\n"
        "    def contains(self, _): return True\n"
        "class F:\n"
        "    def get_role(self): return tree.Atspi.Role.FRAME\n"
        "    def get_name(self): return 'Untitled'\n"
        "    def get_state_set(self): return S()\n"
        "class A:\n"
        "    def get_name(self): return 'Notes'\n"
        "    def get_process_id(self): return 42\n"
        "    def get_child_count(self): return 2\n"
        "    def get_child_at_index(self, _): return F()\n"
        "class D:\n"
        "    def get_child_count(self): return 1\n"
        "    def get_child_at_index(self, _): return A()\n"
        "tree.Atspi.get_desktop = lambda _n: D()\n"
        "tree._frame_bounds = lambda _f: tree.Rect(0.0, 0.0, 800.0, 600.0)\n"
        "win = SimpleNamespace(id=1, app_id='notes.desktop', title='Untitled', pid=42, "
        "frame=tree.Rect(0, 0, 800, 600), buffer=tree.Rect(0, 0, 800, 600))\n"
        "try:\n"
        "    tree.find_frame(win)\n"
        "    raise SystemExit(2)\n"
        "except tree.TreeError as e:\n"
        "    assert e.error == 'ambiguous', e.error\n"
    )
    res = subprocess.run(["/usr/bin/python3", "-c", probe], env={**os.environ, "PYTHONPATH": src_root},
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


async def test_gpu_speaker_cancellation_poisons_process():
    """VC-03: Cancelling an in-flight GPU request kills and poisons the worker to prevent stale audio."""
    import asyncio
    from mei.channels.voice.worker.gpu_speaker import GpuSpeaker, _Say
    from mei.channels.voice.audio.types import VoiceError

    proc = await asyncio.create_subprocess_exec(
        "python3", "-c", "import time; time.sleep(30)",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    speaker = GpuSpeaker(proc)
    task = asyncio.create_task(speaker._ask(_Say(text="first"), 10.0))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert speaker.poisoned
    await proc.wait()
    try:
        await speaker._ask(_Say(text="second"), 1.0)
        raise AssertionError("poisoned GpuSpeaker should fail")
    except VoiceError:
        pass


def test_pipewire_targets_disable_silent_fallback():
    """VC-08: Targeted PipeWire sources, sinks, and echo-cancel config disable silent fallback."""
    from mei.channels.voice.audio.pipewire import NO_FALLBACK, canceller_config

    cfg = canceller_config("mei.echo-cancel.1", mic="alsa_input.usb", output="alsa_output.usb")
    assert cfg.count(NO_FALLBACK) == 2


def test_spoken_approval_requires_completed_playback_and_matching_conversation(tmp_path):
    """R2-08: Spoken approval is not armed before playback finishes and checks conversation binding."""
    said: list[str] = []
    store = Store(tmp_path / "mei.db")
    try:
        with store.tx() as tx:
            conv = repo.create_conversation(tx, "t")
            task = repo.create_task(tx, conv["id"], "m0", {"id": "fake"})
            batch_id = agent.create_batch(tx, task, "m1", [{"id": "c1", "name": "fs.move", "arguments": "{}"}], 0)
            act_id = agent.batch_actions(tx, batch_id)[0]["id"]
            tx.execute("UPDATE actions SET effects = ? WHERE id = ?",
                       (json.dumps({"mutates": "local", "undo": "recorded", "loses_data": False,
                                    "visibility": "private", "disclosure": "none"}), act_id))
        eng = type("_E", (), {"store": store})()
        replies = Replies(eng, say=said.extend, end=lambda: None)
        replies.follow(task["id"])
        replies.publish(Envelope(
            v=2, type="approval.requested", event_id="e1", epoch="ep", at="",
            required=True, seq=1, conversation_id=conv["id"], task_id=task["id"],
            payload={"approval": {"id": "ap1", "action_id": act_id, "card": {"title": "Move file"}}},
        ))
        assert replies.asking is None  # not confirmable before readback completes
        assert replies.arm_asking() is True
        assert replies.asking == "ap1"
        assert replies.asking_for(conv["id"]) == "ap1"
        assert replies.asking_for("other-conv") is None
        replies.clear_asking()
        assert replies.asking is None
    finally:
        store.close()


async def test_gemini_prompt_block_completes_filtered_without_retrying():
    """R2-17: Gemini promptFeedback.blockReason yields Done(cut='filtered') in 1 call."""
    from mei.models.base import Done
    from mei.models.providers.gemini import GeminiProvider

    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        sse = 'data: {"promptFeedback": {"blockReason": "SAFETY"}}\n\n'
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = GeminiProvider(client, label="Gemini", base_url="https://gemini.test", model="gemini-2.5-flash")
        req = ModelRequest(messages=[ChatTurn(role="user", content="test")])
        events = [e async for e in p.stream(req)]
    assert calls == 1
    assert any(isinstance(e, TextDelta) and "SAFETY" in e.text for e in events)
    assert any(isinstance(e, Done) and e.cut == "filtered" for e in events)


async def test_openai_chat_streams_refusal_and_requests_usage_with_400_fallback():
    """R2-18 & R2-26: OpenAI refusal deltas stream visibly; include_usage retries cleanly on HTTP 400."""
    from mei.models.base import Usage

    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {"message": "unknown field stream_options"}})
        sse = (
            'data: {"choices": [{"delta": {"refusal": "I cannot assist with that."}}]}\n\n'
            'data: {"choices": [{"delta": {}, "finish_reason": "stop"}], '
            '"usage": {"prompt_tokens": 11, "completion_tokens": 6}}\n\n'
            'data: [DONE]\n\n'
        )
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = OpenAIChatProvider(client, label="OpenAI", url="https://api.example.test/v1/chat/completions",
                               model="gpt-5", include_usage=True)
        req = ModelRequest(messages=[ChatTurn(role="user", content="hi")])
        events = [e async for e in p.stream(req)]
    assert bodies[0].get("stream_options") == {"include_usage": True}
    assert "stream_options" not in bodies[1]
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "I cannot assist with that."
    assert any(isinstance(e, Usage) and e.input_tokens == 11 and e.output_tokens == 6 for e in events)


def test_memories_pagination_and_deterministic_ordering(tmp_path):
    """R2-28: Memories supports offset/limit pagination and reports total + pending."""
    from mei.agent.engine import Engine
    from mei.protocol import MemoriesArgs

    store = Store(tmp_path / "mei.db")
    try:
        eng = Engine(store, _NullPub(), fake_factory, env=make_world(tmp_path))
        with store.tx() as tx:
            for i in range(5):
                memory.add_memory(tx, f"fact number {i}", provenance="user_stated", status="active",
                                  task_id=None, conversation_id=None)
            memory.add_memory(tx, "pending fact", provenance="untrusted", status="pending_review",
                              task_id=None, conversation_id=None)
        p1 = eng.memories(MemoriesArgs(status="active", limit=2, offset=0))
        p2 = eng.memories(MemoriesArgs(status="active", limit=2, offset=2))
        p3 = eng.memories(MemoriesArgs(status="active", limit=2, offset=4))
        assert p1["total"] == 5 and p1["pending"] == 1
        seen_ids = [m["id"] for m in (*p1["memories"], *p2["memories"], *p3["memories"])]
        assert len(seen_ids) == 5 and len(set(seen_ids)) == 5
    finally:
        store.close()


async def test_watch_lock_verifies_owner_fails_closed_and_ignores_out_of_order_replies():
    """R2-09: watch_lock fails closed when unowned, rejects spoofed senders, and drops stale replies."""
    import asyncio
    from dbus_fast import Message, MessageType
    from mei.channels.dbus.screen import SCREENSAVER, watch_lock

    handlers = []
    seen: list[bool] = []
    slow_reply = asyncio.Event()

    class FakeBus:
        def add_message_handler(self, fn):
            handlers.append(fn)

        async def call(self, msg: Message) -> Message:
            if msg.member == "AddMatch":
                return Message(message_type=MessageType.METHOD_RETURN, serial=1, reply_serial=1)
            if msg.member == "GetNameOwner":
                return Message(message_type=MessageType.ERROR, error_name="org.freedesktop.DBus.Error.NameHasNoOwner",
                               serial=2, reply_serial=2)
            if msg.member == "GetActive":
                if msg.destination == ":1.slow":
                    await slow_reply.wait()
                    return Message(message_type=MessageType.METHOD_RETURN, signature="b", body=[False], serial=3, reply_serial=3)
                return Message(message_type=MessageType.METHOD_RETURN, signature="b", body=[False], serial=4, reply_serial=4)
            raise AssertionError(msg.member)

    async def on_lock(locked: bool) -> None:
        seen.append(locked)

    await watch_lock(FakeBus(), on_lock)  # type: ignore[arg-type]
    assert seen == [True]  # fails closed when unowned

    # Spoofed signal while unowned is ignored.
    handlers[0](Message(message_type=MessageType.SIGNAL, sender=":1.evil", path="/org/gnome/ScreenSaver",
                        interface=SCREENSAVER, member="ActiveChanged", signature="b", body=[False]))
    await asyncio.sleep(0)
    assert seen == [True]

    # Slow owner acquires name -> GetActive starts; before it returns, owner vanishes -> locked=True.
    handlers[0](Message(message_type=MessageType.SIGNAL, sender="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                        interface="org.freedesktop.DBus", member="NameOwnerChanged", signature="sss",
                        body=[SCREENSAVER, "", ":1.slow"]))
    await asyncio.sleep(0)
    handlers[0](Message(message_type=MessageType.SIGNAL, sender="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                        interface="org.freedesktop.DBus", member="NameOwnerChanged", signature="sss",
                        body=[SCREENSAVER, ":1.slow", ""]))
    await asyncio.sleep(0)
    slow_reply.set()
    await asyncio.sleep(0)
    # Stale False from :1.slow must be dropped!
    assert seen[-1] is True

    # Real owner takes over and reports unlocked; spoofed peer still rejected.
    handlers[0](Message(message_type=MessageType.SIGNAL, sender="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                        interface="org.freedesktop.DBus", member="NameOwnerChanged", signature="sss",
                        body=[SCREENSAVER, "", ":1.real"]))
    await asyncio.sleep(0.02)
    assert seen[-1] is False
    handlers[0](Message(message_type=MessageType.SIGNAL, sender=":1.evil", path="/org/gnome/ScreenSaver",
                        interface=SCREENSAVER, member="ActiveChanged", signature="b", body=[True]))
    await asyncio.sleep(0)
    assert seen[-1] is False
    handlers[0](Message(message_type=MessageType.SIGNAL, sender=":1.real", path="/org/gnome/ScreenSaver",
                        interface=SCREENSAVER, member="ActiveChanged", signature="b", body=[True]))
    await asyncio.sleep(0)
    assert seen[-1] is True


def test_failed_started_mutation_records_unknown_disposition_and_counts_as_mutated(tmp_path):
    """RT-03: Failed started mutating actions record Disposition.UNKNOWN so ledger.mutated() is True."""
    from mei.agent.runner import ledger

    store = Store(tmp_path / "mei.db")
    try:
        with store.tx() as tx:
            conv = repo.create_conversation(tx, "t")
            task = repo.create_task(tx, conv["id"], "m0", {"id": "fake"})
            batch_id = agent.create_batch(tx, task, "m1", [{"id": "c1", "name": "fs_move", "arguments": "{}"}], 0)
            act_id = agent.batch_actions(tx, batch_id)[0]["id"]
            agent.update_action(tx, act_id, E.AUTHORIZED, capability="fs.move",
                                effects={"mutates": "local", "undo": "recorded"})
            agent.update_action(tx, act_id, E.STARTED, epoch=store.epoch)
            ledger.finish_action(tx, task, agent.get_action(tx, act_id), E.FAILED,
                                 "timed out", is_error=True, disposition=Disposition.UNKNOWN, error="timeout")
        assert ledger.mutated(store, task["id"]) is True
    finally:
        store.close()
