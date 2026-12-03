"""Unit tests for structured JSON logging, redaction, and contextvars correlation."""

import json
import logging

from mei.ops.logging import _JsonFormatter, bind_log_context, redact


def _format_record(msg: str, *, extra: dict | None = None) -> dict:
    record = logging.LogRecord("mei.test", logging.INFO, __file__, 1, msg, (), None)
    if extra:
        for k, v in extra.items():
            setattr(record, k, v)
    return json.loads(_JsonFormatter().format(record))


def test_bind_log_context_propagates_and_resets_correlation_ids():
    before = _format_record("outside")
    assert "conversation_id" not in before
    assert "task_id" not in before
    assert "turn_id" not in before

    with bind_log_context(conversation_id="conv-1", task_id="task-1"):
        outer = _format_record("in task")
        assert outer["conversation_id"] == "conv-1"
        assert outer["task_id"] == "task-1"
        assert "turn_id" not in outer

        with bind_log_context(turn_id="turn-9"):
            inner = _format_record("in turn")
            assert inner["conversation_id"] == "conv-1"
            assert inner["task_id"] == "task-1"
            assert inner["turn_id"] == "turn-9"

        after_turn = _format_record("back in task")
        assert after_turn["task_id"] == "task-1"
        assert "turn_id" not in after_turn

    after = _format_record("after all")
    assert "conversation_id" not in after
    assert "task_id" not in after


def test_explicit_extra_overrides_bound_context_and_redacts_secrets():
    with bind_log_context(task_id="task-bound"):
        overridden = _format_record("Authorization: Bearer sk-1234567890abcdef", extra={"task_id": "task-explicit"})
    assert overridden["task_id"] == "task-explicit"
    assert "sk-1234567890abcdef" not in overridden["msg"]
    assert "[redacted]" in redact("Bearer abcdefghijklmnop")


def test_obs01_recent_logs_ring_preserves_correlation_ids_and_redaction():
    """OBS-01: Settings GetLogs ring retains allowlisted correlation IDs while scrubbing secrets."""
    from mei.ops.logging import RecentLogs

    ring = RecentLogs(size=10)
    with bind_log_context(conversation_id="c-42", task_id="t-99", turn_id="turn-7"):
        rec = logging.LogRecord("mei.test", logging.INFO, __file__, 1, "key=sk-1234567890abcdef", (), None)
        ring.emit(rec)
    [entry] = ring.after(0)
    assert entry["conversation_id"] == "c-42"
    assert entry["task_id"] == "t-99"
    assert entry["turn_id"] == "turn-7"
    assert "sk-1234567890abcdef" not in entry["msg"]
