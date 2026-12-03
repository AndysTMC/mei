"""Shared bubblewrap jail & systemd user-scope helpers.

Single source of truth for bwrap base isolation flags, descriptor-bind capability probing (OPS-03),
system read-only binds, and systemd-run cgroup wrappers used by `tools/sandbox/runner.py`,
`tools/os/pdf.py`, `tools/computer/jail.py`, and `channels/voice/jail.py`.
"""

import os
import subprocess
from collections.abc import Iterable
from functools import lru_cache

BWRAP = "/usr/bin/bwrap"
SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"


def bwrap_available(bwrap: str = BWRAP) -> bool:
    return os.access(bwrap, os.X_OK)


@lru_cache(maxsize=8)
def bwrap_supports_fd_binds(bwrap: str = BWRAP) -> bool:
    """True when `bwrap` exists and supports `--ro-bind-fd` and `--bind-fd` (bubblewrap >= 0.10, OPS-03)."""
    if not bwrap_available(bwrap):
        return False
    try:
        out = subprocess.run([bwrap, "--help"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    text = f"{out.stdout}\n{out.stderr}"
    return "--ro-bind-fd" in text and "--bind-fd" in text


def bwrap_base(*, network: bool = False, clearenv: bool = True) -> list[str]:
    """Common bubblewrap isolation header: private namespaces, die-with-parent, new session."""
    args = ["--unshare-all", "--die-with-parent", "--new-session"]
    if clearenv:
        args.append("--clearenv")
    if network:
        args.append("--share-net")
    return args


def system_ro_binds(*extra: str, ld_cache: bool = False, full_etc: bool = False,
                    extra_links: tuple[str, ...] = ()) -> list[str]:
    """Minimal read-only OS prefix binds common to Mei's jails."""
    args = ["--ro-bind", "/usr", "/usr"]
    if full_etc:
        args += ["--ro-bind", "/etc", "/etc"]
        if os.path.isdir("/etc/ssh"):
            args += ["--tmpfs", "/etc/ssh"]
    for link in ("/lib", "/lib64", "/bin", *extra_links):
        args += ["--ro-bind-try", link, link]
    if ld_cache and not full_etc:
        args += ["--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache"]
    for path in extra:
        args += ["--ro-bind-try", path, path]
    return args


def base_mounts() -> list[str]:
    return ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]


def systemd_scope_args(limits: Iterable[str], *, unit: str | None = None,
                       systemd_run: str = SYSTEMD_RUN) -> list[str]:
    """Transient `systemd-run --user --scope` prefix with resource-limit properties."""
    args = [systemd_run, "--user", "--scope", "--quiet", "--collect"]
    if unit:
        args.append(f"--unit={unit}")
    args.extend(f"--property={prop}" for prop in limits)
    args.append("--")
    return args
