"""Wave 1 release-blocker regression tests (REL-101/102/104, SEC-101/102/103, CR-H05/M04/M05)."""

import asyncio
import datetime
import json
import os

import httpx
import pytest

from agent_harness import Harness, call, put, turn
from mei import app
from mei.agent.context import assembler as context
from mei.domain.states import Disposition, Execution, TaskState
from mei.memory.store import agent, repo
from mei.models import factory
from mei.models.base import ProviderError
from mei.models.transport import catalog as models
from mei.protocol import (
    Config,
    Privacy,
    ProviderConfig,
    ProviderSettings,
    SubmitInputArgs,
    TaskCommandArgs,
    UpdateConfigArgs,
)
from mei.tools.base import ActionContext, Capability, CapabilityError, Effects, Env, Mount, RunSpec
from mei.tools.builtin import fs_at, fs_write
from mei.tools.builtin.fs_write import EditParams, FsEdit
from mei.tools.os.pdf import PdfPages, PdfToText
from mei.tools.os.watch import SecretWatch
from mei.tools.sandbox.runner import Sandbox

S, E = TaskState, Execution


# ── REL-101: Pause/Resume & Action Control ──────────────────────────────────


async def test_rel101_pause_during_busy_check_and_duplicate_resume_hold_action(tmp_path):
    """Pause arriving during `await cap.busy()` must hold the action, and replayed Resume/Pause
    commands must never clear a newer hold or re-apply an old hold."""
    busy_entered = asyncio.Event()
    release_busy = asyncio.Event()
    ran = 0

    class SlowBusyParams(fs_write.msgspec.Struct, kw_only=True):
        note: str = "x"

    class SlowBusyCap(Capability):
        name = "test.slow_busy"
        summary = "Test capability whose busy check yields."
        Params = SlowBusyParams

        def effects(self, p, env: Env) -> Effects:
            return Effects()

        def describe(self, p, env: Env) -> str:
            return "Slow busy check"

        async def busy(self, p, ctx: ActionContext) -> str:
            busy_entered.set()
            await release_busy.wait()
            return ""

        async def run(self, p, ctx: ActionContext):
            nonlocal ran
            ran += 1
            from mei.tools.base import ActionResult
            return ActionResult(ok=True, observation="ran", summary="ran")

    from mei.tools.registry import Registry

    h = Harness(tmp_path, script=[turn(call("test_slow_busy", note="1")), {"text": "Done."}])
    h.engine.loop.d.registry = Registry([*h.engine.loop.d.registry._by_name.values(), SlowBusyCap()])

    r = h.submit("run slow busy")
    task_id = r["task_id"]
    await asyncio.wait_for(busy_entered.wait(), timeout=5)

    # Pause while cap.busy() is awaited: action must NOT run after busy() returns "".
    paused = h.engine.pause(TaskCommandArgs(command_id="p-1", task_id=task_id))
    assert paused["paused"] is True and paused["duplicate"] is False
    release_busy.set()

    async with asyncio.timeout(5):
        while h.task(task_id)["state"] != S.WAITING_RESOURCE:
            await asyncio.sleep(0.02)
    assert ran == 0

    # Resume once with r-1, then immediately Pause again with p-2 before the action runs,
    # then replay stale r-1: duplicate Resume MUST NOT clear the newer p-2 hold!
    h.engine.resume(TaskCommandArgs(command_id="r-1", task_id=task_id))
    h.engine.pause(TaskCommandArgs(command_id="p-2", task_id=task_id))
    dup = h.engine.resume(TaskCommandArgs(command_id="r-1", task_id=task_id))
    assert dup["duplicate"] is True
    assert task_id in h.engine.loop.d.held
    await asyncio.sleep(0.15)
    assert ran == 0

    # Fresh Resume r-2 releases the hold; replaying stale p-1 afterwards MUST NOT re-hold.
    h.engine.resume(TaskCommandArgs(command_id="r-2", task_id=task_id))
    dup_pause = h.engine.pause(TaskCommandArgs(command_id="p-1", task_id=task_id))
    assert dup_pause["duplicate"] is True
    assert task_id not in h.engine.loop.d.held

    assert await h.until(task_id) == S.COMPLETED
    assert ran == 1


async def test_rel101_resume_interrupted_transitions_before_concurrent_submit(tmp_path):
    """Resuming an INTERRUPTED task must transition it to RUNNING inside the transaction so an
    immediate SubmitInput steers it instead of cancelling it as interrupted."""
    h = Harness(tmp_path, script=[{"text": "Finished resumed turn."}])
    with h.store.tx() as tx:
        conv = repo.create_conversation(tx, "interrupted conv")
        msg = repo.add_message(tx, conv["id"], "user", "first")
        task = repo.create_task(tx, conv["id"], msg["id"], {"id": "fake", "model": "fake-1"})
        repo.set_task_state(tx, task["id"], S.RUNNING)
        repo.set_task_state(tx, task["id"], S.INTERRUPTED, error="restarted")

    res = h.engine.resume(TaskCommandArgs(command_id="res-1", task_id=task["id"]))
    assert res["state"] == S.RUNNING
    assert repo.task(h.store, task["id"])["state"] == S.RUNNING

    steered = h.engine.submit_input(SubmitInputArgs(
        command_id="sub-steer", text="also check this", conversation_id=conv["id"],
    ))
    assert steered["steer"] is True and steered["task_id"] == task["id"]
    assert await h.until(task["id"]) == S.COMPLETED


def test_rel101_update_action_forbids_execution_kwarg_override(tmp_path):
    """`agent.update_action(..., execution=...)` must raise ValueError rather than bypassing validation."""
    h = Harness(tmp_path)
    with h.store.tx() as tx:
        conv = repo.create_conversation(tx, "c")
        msg = repo.add_message(tx, conv["id"], "user", "hi")
        task = repo.create_task(tx, conv["id"], msg["id"], {"id": "fake", "model": "fake-1"})
        a_msg = repo.add_message(tx, conv["id"], "assistant", "", task_id=task["id"])
        batch_id = agent.create_batch(tx, task, a_msg["id"], [{"id": "c1", "name": "fs_read_text", "arguments": "{}"}], 1)
        act = agent.batch_actions(tx, batch_id)[0]
        with pytest.raises(ValueError, match="execution"):
            agent.update_action(tx, act["id"], E.AUTHORIZED, execution="SUCCEEDED")


# ── REL-102 & REL-104: Version-Checked FsEdit & CRLF Consistency ────────────


@pytest.mark.parametrize("style", ["atomic_rename", "in_place"])
async def test_rel102_fs_edit_rejects_concurrent_save_without_overwriting(tmp_path, monkeypatch, style):
    """An editor save landing during FsEdit's backup gap must be preserved intact and never overwritten."""
    h = Harness(tmp_path)
    target_file = put(h.env, "~/Documents/notes.txt", "alpha\nbeta\n")
    judged = str(target_file.resolve())
    ctx = ActionContext(h.env, "act-edit-1", "conv-1", "task-1", {"path": (judged,)})
    real_backup = fs_write.backup_async

    async def backup_then_editor_save(*args, **kwargs):
        saved = await real_backup(*args, **kwargs)
        if style == "atomic_rename":
            tmp = target_file.with_name(".editor-tmp")
            tmp.write_text("alpha\nEDITOR-NEWER-SAVE\n", encoding="utf-8")
            os.replace(tmp, target_file)
        else:
            target_file.write_text("alpha\nEDITOR-NEWER-SAVE\n", encoding="utf-8")
        return saved

    monkeypatch.setattr(fs_write, "backup_async", backup_then_editor_save)

    with pytest.raises(CapabilityError) as err:
        await FsEdit().run(EditParams(path="~/Documents/notes.txt", old="alpha", new="ALPHA"), ctx)
    assert err.value.error_class == "changed"
    # Concurrent editor save must survive untouched, and stale backup must be cleaned up.
    assert target_file.read_text(encoding="utf-8") == "alpha\nEDITOR-NEWER-SAVE\n"
    assert not (ctx.backup_dir / "notes.txt").exists()


def test_rel102_rename_exchange_restores_microsecond_concurrent_save(tmp_path, monkeypatch):
    """If a newer save lands between pre-check and RENAME_EXCHANGE, RENAME_EXCHANGE swaps it back
    and raises FileChangedError without losing the newer bytes."""
    target = tmp_path / "doc.txt"
    target.write_bytes(b"original\n")
    st = target.stat()
    expected = fs_at.ExpectedFile(st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, fs_write.sha256(b"original\n"), 1024)
    real_matches = fs_at._matches_expected
    calls = 0

    def match_then_swap_on_first(dir_fd, name, exp):
        nonlocal calls
        calls += 1
        ok = real_matches(dir_fd, name, exp)
        if calls == 1:
            # Simulate a concurrent atomic save landing after pre-check and before RENAME_EXCHANGE.
            ed = tmp_path / ".ed-tmp"
            ed.write_bytes(b"CONCURRENT-EDITOR-SAVE\n")
            os.replace(ed, target)
        return ok

    monkeypatch.setattr(fs_at, "_matches_expected", match_then_swap_on_first)
    dir_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        with pytest.raises(fs_at.FileChangedError):
            fs_at.write_atomic(dir_fd, "doc.txt", b"mei-edit\n", "act-exch", replace=True, expected=expected)
    finally:
        os.close(dir_fd)

    assert target.read_bytes() == b"CONCURRENT-EDITOR-SAVE\n"
    assert not (tmp_path / fs_at.temp_name("act-exch")).exists()


async def test_rel104_fs_edit_verify_and_probe_handle_crlf_files(tmp_path):
    """CRLF line endings must verify as passed and probe as CONFIRMED after FsEdit."""
    h = Harness(tmp_path)
    target_file = h.env.path("~/Documents/win.txt")
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_bytes(b"line1\r\nold_val\r\nline3\r\n")
    judged = str(target_file.resolve())
    ctx = ActionContext(h.env, "act-crlf-1", "conv-1", "task-1", {"path": (judged,)})
    params = EditParams(path="~/Documents/win.txt", old="old_val", new="new_val")

    res = await FsEdit().run(params, ctx)
    assert res.ok
    assert target_file.read_bytes() == b"line1\r\nnew_val\r\nline3\r\n"
    check = await FsEdit().verify(params, res, ctx)
    assert check.status == "passed"
    assert await FsEdit().probe(params, ctx) == Disposition.CONFIRMED

    # If the file still holds the original CRLF bytes (crash before replace), probe returns NONE.
    target_file.write_bytes(b"line1\r\nold_val\r\nline3\r\n")
    assert await FsEdit().probe(params, ctx) == Disposition.NONE


# ── SEC-101: Sensitive Read Provenance Floor ────────────────────────────────


@pytest.mark.parametrize("cloud_files", ["always", "pointed"])
async def test_sec101_sensitive_read_approved_locally_stays_off_cloud_models(tmp_path, cloud_files):
    """A sensitive file (.env) read with local approval must stay withheld after switching to a
    cloud model — even under cloud_files='always' or when the user named the file."""
    h = Harness(tmp_path, cloud=False, cloud_files=cloud_files,
                script=[turn(call("fs_read_text", path="~/project/.env")), {"text": "Saw it locally."}])
    put(h.env, "~/project/.env", "SUPER_SECRET_TOKEN=xyz-987654")
    r = h.submit("check ~/project/.env")
    assert await h.until(r["task_id"]) == S.WAITING_APPROVAL
    h.approve(r["task_id"])
    assert await h.until(r["task_id"]) == S.COMPLETED

    # Verify the persisted action result recorded sensitive=True.
    [act] = h.actions(r["task_id"])
    assert json.loads(act["result"]).get("sensitive") is True

    # Now switch to a cloud provider in the same conversation (preserving call_log!).
    before_reqs = len(h.requests())
    rev, cfg = repo.get_config(h.store)
    h.engine.update_config(UpdateConfigArgs(
        revision=rev,
        config=Config(
            active="fake",
            providers={"fake": ProviderSettings(
                model="fake-1",
                options={"delay_ms": 0, "call_log": str(h.log), "cloud": True, "script": [{"text": "Cloud ok."}]},
            )},
            privacy=Privacy(cloud_files=cloud_files), approvals=cfg.approvals, clients=cfg.clients, memory=cfg.memory,
        ),
    ))
    r2 = h.submit("summarize what we found", conversation_id=r["conversation_id"])
    assert await h.until(r2["task_id"]) == S.COMPLETED

    assert len(h.requests()) == before_reqs + 1
    cloud_req = h.requests()[-1]
    assert "SUPER_SECRET_TOKEN" not in json.dumps(cloud_req)


async def test_sec101_sensitive_read_approved_for_provider_a_withheld_from_provider_b(tmp_path):
    """Sensitive read approved for provider A must be withheld when later replayed to provider B."""
    h = Harness(tmp_path, cloud=True, cloud_files="always",
                script=[turn(call("fs_read_text", path="~/project/.env")), {"text": "ok"}])
    put(h.env, "~/project/.env", "API_SECRET=provider-a-only")
    r = h.submit("read ~/project/.env")
    assert await h.until(r["task_id"]) == S.WAITING_APPROVAL
    h.approve(r["task_id"])
    assert await h.until(r["task_id"]) == S.COMPLETED
    [act] = h.actions(r["task_id"])
    res_payload = json.loads(act["result"])

    def make_inputs(provider_id: str) -> context.Inputs:
        return context.Inputs(
            h.store, h.env, h.engine.loop.d.registry, Privacy(cloud_files="always"),
            ProviderConfig(id=provider_id, model="m", options={"cloud": True}),
            datetime.datetime.now(datetime.UTC),
        )

    assert context._may_send(make_inputs("fake"), act, res_payload) is True
    assert context._may_send(make_inputs("openai"), act, res_payload) is False
    # Untracked file_content with no sources is also withheld under cloud_files="always".
    untracked = {
        "capability": "shell.output", "approval_id": None, "grant_id": None,
        "decision_reason": "", "resources": "[]",
    }
    assert context._may_send(make_inputs("openai"), untracked, {"data_class": "file_content", "sources": []}) is False


# ── SEC-102 & CR-M05: Credential-Origin Race & URL Validation ──────────────


async def test_sec102_endpoint_change_during_keyring_lookup_blocks_chat_and_discovery(tmp_path):
    """Changing the configured endpoint while `key_for()` is in flight must block both chat and
    model discovery from sending the fetched key to the outdated endpoint."""
    h = Harness(tmp_path)
    rev, cfg = repo.get_config(h.store)
    h.engine.update_config(UpdateConfigArgs(
        revision=rev,
        config=Config(
            active="custom",
            providers={"custom": ProviderSettings(model="m", url="https://gw-a.example/v1/chat/completions")},
            privacy=cfg.privacy, approvals=cfg.approvals, clients=cfg.clients, memory=cfg.memory,
        ),
    ))

    sent: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(str(req.url))
        return httpx.Response(200, json={"data": [{"id": "m"}]})

    async def racing_key_for(_pid: str) -> str:
        # Simulate Settings changing custom URL to gw-b while keyring lookup is awaiting.
        r_now, c_now = repo.get_config(h.store)
        h.engine.update_config(UpdateConfigArgs(
            revision=r_now,
            config=Config(
                active="custom",
                providers={"custom": ProviderSettings(model="m", url="https://gw-b.example/v1/chat/completions")},
                privacy=c_now.privacy, approvals=c_now.approvals, clients=c_now.clients, memory=c_now.memory,
            ),
        ))
        return "  sk-rotated-gw-b-secret  "

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        make = app.provider_factory(client, racing_key_for, store=h.store)
        with pytest.raises(ProviderError, match="endpoint no longer matches"):
            await make(ProviderConfig(id="custom", model="m", url="https://gw-a.example/v1/chat/completions"))

        # Reset back to gw-a and test model_lister race as well.
        r_now, c_now = repo.get_config(h.store)
        h.engine.update_config(UpdateConfigArgs(
            revision=r_now,
            config=Config(
                active="custom",
                providers={"custom": ProviderSettings(model="m", url="https://gw-a.example/v1/chat/completions")},
                privacy=c_now.privacy, approvals=c_now.approvals, clients=c_now.clients, memory=c_now.memory,
            ),
        ))
        lister = app.model_lister(h.store, client, racing_key_for)
        out = await lister("custom", "https://gw-a.example/v1/chat/completions")
        assert "Save this endpoint in Settings first" in out["error"]
        assert sent == []


async def test_sec102_discovery_origin_guard_matches_chat_and_validates_schemes():
    """Custom configured_url restricts discovery even for empty or built-in URLs; bad schemes fail uniformly."""
    assert not models.credential_allowed("openai", "", "https://proxy.corp.example/v1/chat/completions")
    assert not models.credential_allowed(
        "openai", "https://api.openai.com/v1/chat/completions", "https://proxy.corp.example/v1/chat/completions",
    )
    assert models.credential_allowed(
        "openai", "https://proxy.corp.example/v1/models", "https://proxy.corp.example/v1/chat/completions",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200))) as client:
        with pytest.raises(ProviderError, match="invalid endpoint URL"):
            await factory.build(
                ProviderConfig(id="custom", model="m", url="ftp://example.com/v1"),
                client,
                lambda _pid: asyncio.sleep(0, result=""),
            )


# ── SEC-103 & CR-H05: Fail-Closed Secret Coverage & PDF Bwrap Probe ─────────


def test_sec103_secrets_under_fails_closed_on_unreadable_subdir_and_stops_at_limit(tmp_path):
    """Unreadable subdirs must return complete=False, and large flat dirs must stop at limit."""
    h = Harness(tmp_path)
    proj = h.env.path("~/Projects/locked")
    unreadable = proj / "secret_box"
    unreadable.mkdir(parents=True)
    (unreadable / ".env").write_text("TOKEN=hidden", encoding="utf-8")
    unreadable.chmod(0o000)
    try:
        if os.geteuid() != 0:
            _, complete_path = h.env.rules.secrets_under(proj)
            assert complete_path is False
            fd = os.open(proj, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                _, complete_fd = h.env.rules.secrets_under(proj, dir_fd=fd)
                assert complete_fd is False
            finally:
                os.close(fd)
    finally:
        unreadable.chmod(0o700)

    flat = h.env.path("~/Projects/flat")
    flat.mkdir(parents=True)
    for i in range(12):
        (flat / f"f{i}.txt").write_text("x", encoding="utf-8")
    _, complete_limit = h.env.rules.secrets_under(flat, limit=5)
    assert complete_limit is False


async def test_sec103_sandbox_refuses_launch_when_secret_watch_incomplete(tmp_path, monkeypatch):
    """When SecretWatch cannot cover all directories (e.g. MAX_FOLDERS hit), Sandbox.run() must
    refuse to spawn the subprocess rather than running with a warning note."""
    from mei.tools.os import watch as watch_mod

    monkeypatch.setattr(watch_mod, "MAX_FOLDERS", 1)
    root = tmp_path / "mount"
    (root / "sub1").mkdir(parents=True)
    (root / "sub2").mkdir(parents=True)
    marker = tmp_path / "ran.marker"

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        spec = RunSpec(
            command=f"touch {marker}",
            cwd=root,
            timeout_s=10,
            mounts=(Mount(root, writable=False, fd=fd),),
            spill=tmp_path / "out.spill",
            sandboxed=False,
            secret=lambda p: p.name == ".env",
        )
        res = await Sandbox().run(spec)
    finally:
        os.close(fd)

    assert res.watch_incomplete is True
    assert res.exit_code is None
    assert not marker.exists()


async def test_sec103_secret_watch_trips_when_new_dir_exceeds_limit(tmp_path, monkeypatch):
    """Losing watch coverage on a directory created mid-run must trip the watch immediately."""
    from mei.tools.os import watch as watch_mod

    monkeypatch.setattr(watch_mod, "MAX_FOLDERS", 1)
    root = tmp_path / "watched"
    root.mkdir()
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    watch = SecretWatch([(root, fd)], lambda p: p.name == ".env", own_fds=True)
    try:
        assert watch.complete is True
        watch.start()
        (root / "midrun").mkdir()
        await asyncio.wait_for(watch.tripped.wait(), timeout=2.0)
        assert watch.complete is False
        assert watch.found == root / "midrun"
    finally:
        watch.close()


def test_cr_h05_pdf_availability_requires_fd_bind_capable_bwrap(tmp_path, monkeypatch):
    """Both PdfToText and PdfPages must probe `bwrap_supports_fd_binds`, not mere executability."""
    from mei.tools.os import pdf as pdf_mod

    fake_bin = tmp_path / "bin"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(pdf_mod, "bwrap_supports_fd_binds", lambda _b: False)

    assert PdfToText.available(tool=str(fake_bin), bwrap=str(fake_bin)) is False
    assert PdfPages.available(tool=str(fake_bin), info=str(fake_bin), bwrap=str(fake_bin)) is False
