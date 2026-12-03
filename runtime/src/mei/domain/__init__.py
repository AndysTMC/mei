"""Zero-dependency domain leaf: enums, centralized constants, errors, frozen models, and core ABCs.

Allowed dependencies: Python stdlib and `msgspec` only (zero internal `mei.*` upward imports, zero I/O).
"""

from .constants import (ComputerLimits, ContextLimits, FileLimits, JournalLimits, SandboxLimits, StreamLimits,
                        TaskLimits)
from .errors import KeyringLockedError, KeyringUnavailableError, MeiError, SecretStoreError
from .ports import (App, BridgePort, DesktopPort, GSettingsPort, Launcher, LogRedactor, MediaPort, MemoryPort, Mount,
                    Notifier, PathEnv, Player, Runner, RunResult, RunSpec, ScreenLockTarget, SecretStore, Seen,
                    StatusPort, TextExtractor, Volume, Window)
from .states import (ACTION_TERMINAL, TERMINAL, WAITING, Disposition, Execution, InvalidTransition, TaskState,
                     Verification, can_transition, check_action_transition, check_transition)
from .types import (AVAILABLE, CONTENT_CLASSES, LOCAL_UNDOABLE, READ_ONLY, WORKSPACE, ActionResult, Availability,
                    CapabilityError, CheckResult, DataClass, DisclosureScope, Effects, ErrorClass, Resource)

__all__ = [
    "ACTION_TERMINAL", "AVAILABLE", "CONTENT_CLASSES", "LOCAL_UNDOABLE", "READ_ONLY", "TERMINAL", "WAITING",
    "WORKSPACE", "ActionResult", "App", "Availability", "BridgePort", "CapabilityError", "CheckResult",
    "ComputerLimits", "ContextLimits", "DataClass", "DesktopPort", "DisclosureScope", "Disposition", "Effects",
    "ErrorClass", "Execution", "FileLimits", "GSettingsPort", "InvalidTransition", "JournalLimits",
    "KeyringLockedError", "KeyringUnavailableError", "Launcher", "LogRedactor", "MediaPort", "MeiError", "MemoryPort",
    "Mount", "Notifier", "PathEnv", "Player", "Resource", "RunResult", "RunSpec", "Runner", "SandboxLimits",
    "ScreenLockTarget", "SecretStore", "SecretStoreError", "Seen", "StatusPort", "StreamLimits", "TaskLimits",
    "TaskState", "TextExtractor", "Verification", "Volume", "Window", "can_transition", "check_action_transition",
    "check_transition",
]
