"""Centralized immutable domain constants and operational limits.

Zero-dependency leaf module: consolidates budgets, timeouts, retry limits, journal caps, and
filesystem/sandbox bounds so operational ceilings have a single auditable home.
"""

from types import MappingProxyType
from typing import Final, final


@final
class ContextLimits:
    """Character budgets and truncation bounds for LLM context assembly (ADR 0037)."""

    MAX_OBSERVATION_CHARS: Final[int] = 50_000  # hard cap per tool observation stored/sent to models
    BUDGET_CHARS: Final[MappingProxyType[str, int]] = MappingProxyType({
        "cloud": 400_000,  # generous char budget for remote cloud models until per-model token limits land
        "local": 64_000,   # conservative budget for on-device Ollama/llama.cpp context windows
    })
    KEEP_WHOLE: Final[int] = 3          # newest current-task tool observations kept unshortened
    SHORTENED_CHARS: Final[int] = 2_000  # prefix kept when older tool observations must be trimmed
    MAX_PRIOR_ACTIONS_NOTED: Final[int] = 12  # prior-task action summary cap per collapsed turn


@final
class StreamLimits:
    """Streaming cadence, HTTP framing caps, credential thresholds, and pre-stream retry bounds."""

    DELTA_COALESCE_S: Final[float] = 0.033    # ~30 Hz UI delta publish ceiling to keep Shell calm
    DRAFT_EVERY_S: Final[float] = 2.0         # periodic draft checkpoint interval for crash recovery
    DRAFT_EVERY_CHARS: Final[int] = 2_048     # char threshold for intermediate draft persistence
    CALL_TIMEOUT_S: Final[float] = 600.0      # overall ceiling for one streamed model response
    MAX_ATTEMPTS: Final[int] = 3              # max pre-stream attempts on transient errors
    RETRY_BASE_S: Final[float] = 1.0          # base exponential backoff delay (1s, 3s, …)
    MAX_RETRY_WAIT_S: Final[float] = 60.0     # refuse Retry-After waits longer than one minute
    MAX_RESPONSE_BYTES: Final[int] = 8 * 1024 * 1024  # cap single streamed HTTP body size
    MAX_ERROR_BODY_BYTES: Final[int] = 64 * 1024      # cap error body read before redacting
    MIN_API_KEY_LENGTH: Final[int] = 8        # minimum length for newly stored API keys (SEC-04)


@final
class JournalLimits:
    """Bounded retention ceilings for SQLite durable event and idempotency journals (REL-03)."""

    MAX_EVENTS: Final[int] = 20_000      # 4x MAX_REPLAY_EVENTS so normal reconnect cursors stay valid
    MAX_COMMANDS: Final[int] = 5_000     # idempotency ledger cap; older command_ids expire cleanly
    MAX_REPLAY_EVENTS: Final[int] = 5_000  # max events replayed on Attach before forcing snapshot
    RETENTION_EVERY_S: Final[int] = 3_600  # hourly background maintenance interval


@final
class FileLimits:
    """Filesystem read, write, and backup ceilings to prevent event-loop stalls and disk blowups (PERF-01)."""

    MAX_WRITE_CHARS: Final[int] = 1_000_000        # max text characters written in one fs.write_text call
    MAX_BACKUP_BYTES: Final[int] = 16 * 1024 * 1024  # skip unbounded backup copies above 16 MiB (PERF-01)
    MAX_READ_CHARS: Final[int] = 100_000           # max text characters returned by fs.read_text
    BACKUP_CHUNK_BYTES: Final[int] = 64 * 1024     # chunk size for off-loop fd-to-fd backup copies


@final
class TaskLimits:
    """Agent execution loop guardrails: step budgets, repetition guards, and approval text caps."""

    MORE_CALLS: Final[int] = 25            # extra model calls granted when the user clicks "Keep going"
    MORE_TIME_MS: Final[int] = 30 * 60_000  # extra 30 minutes granted on continuation
    REPEAT_LIMIT: Final[int] = 2           # third identical tool call with no progress is refused
    MAX_REASON_CHARS: Final[int] = 400     # cap model-authored rationale displayed on approval cards


@final
class SandboxLimits:
    """Resource ceilings applied to bubblewrap/systemd-run child scopes."""

    PDF_MEMORY_MAX: Final[str] = "512M"   # hard memory cap for pdftotext/pdftoppm child scopes
    PDF_CPU_QUOTA: Final[str] = "100%"    # single-core CPU cap for PDF rendering
    PDF_TASKS_MAX: Final[int] = 64        # process/thread ceiling for PDF worker scopes
    PDF_TIMEOUT_S: Final[float] = 30.0    # hard timeout per PDF extraction or page render


@final
class ComputerLimits:
    """Computer-use lease cadence, worker startup timeout, and user-activity yield thresholds."""

    LEASE_EVERY_S: Final[float] = 0.25    # control lease renewal cadence (must stay < LEASE_VALID_MS)
    LEASE_VALID_MS: Final[int] = 600      # worker auto-revokes input if core stalls beyond 600 ms
    READY_TIMEOUT_S: Final[float] = 20.0  # worker startup readiness timeout
    USE_IDLE_S: Final[float] = 30.0       # idle window before closing portal session and hiding chip
    ACTIVE_MS: Final[int] = 1_500         # recent pointer/keyboard activity threshold
    OWN_INPUT_MARGIN_MS: Final[int] = 300  # margin separating Mei's injected input from user input
