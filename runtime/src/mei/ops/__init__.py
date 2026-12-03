"""Cross-cutting runtime operations: structured logging, XDG paths, writer locks, and lifecycle plumbing.

Allowed dependencies: `mei.domain` and stdlib only (strict lower layer in the 8-pillar DAG).
"""

from .logging import RECENT, DefaultLogRedactor, bind_log_context, redact, scrub, setup_logging
from .runtime import (OnDemandResource, WriterLock, XdgPaths, cache_home, config_home, data_dir, data_home,
                      drain, is_mei_data_dir, need, spawn, user_dirs, workspaces_dir, writer_lock_path)

__all__ = [
    "RECENT", "DefaultLogRedactor", "OnDemandResource",
    "WriterLock", "XdgPaths", "bind_log_context", "cache_home", "config_home", "data_dir", "data_home", "drain",
    "is_mei_data_dir", "need", "redact", "scrub", "setup_logging", "spawn", "user_dirs", "workspaces_dir",
    "writer_lock_path",
]
