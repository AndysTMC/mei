"""The voice worker's jail (§5.4, spike 0c): models read-only, no network, no session bus, none of
the person's files, and of the runtime directory only PipeWire's socket. With the natural voice on
the GPU (decision 0019), also the NVIDIA device nodes (they reach the GPU, not the network or files)
and the downloaded GPU engine, read-only.
"""

import importlib.util
import os
import sys
from pathlib import Path

import mei
from mei.tools.sandbox.builder import BWRAP, base_mounts, bwrap_available, bwrap_base, system_ro_binds

NVIDIA_DEVICES = ("/dev/nvidiactl", "/dev/nvidia0", "/dev/nvidia-uvm", "/dev/nvidia-uvm-tools")


def available() -> bool:
    return bwrap_available(BWRAP)


def engine_installed() -> bool:
    """Is the local voice engine (the optional `voice` extra) installed? Checked without importing it."""
    return importlib.util.find_spec("sherpa_onnx") is not None


def gpu_engine_for(tts: str, device: str) -> Path | None:
    """The GPU engine's folder when these settings may use the GPU: only Kokoro gains from one
    (spike 0c), and only with an NVIDIA GPU and the engine downloaded. Else None."""
    from .models import gpu as gpu_engine  # here, not at import: the core loads this module without the voice engine
    if tts != "kokoro" or device == "cpu" or not gpu_engine.gpu_present():
        return None
    root = gpu_engine.engine_dir()
    return root if gpu_engine.installed(root) else None


_SYSTEM_ROOTS = (Path("/usr"), Path("/lib"), Path("/lib64"), Path("/bin"))


def _under_any(path: Path, roots: tuple[Path, ...] | list[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def _safe_jail_mounts(base_prefix: Path, prefix: Path, code: Path, executable: Path | None = None, *,
                      home: Path | None = None) -> tuple[list[Path], list[tuple[Path, Path]]]:
    """Minimal read-only directories and symlinks to bind into the voice jail.

    Never binds `/`, system parent directories like `/home`, `/tmp`, `/etc`, or the person's home
    directory (or any ancestor of it). Already-mounted system prefixes (`/usr`, `/lib`, `/lib64`,
    `/bin`) are skipped so a system Python with `sys.base_prefix == '/usr'` never widens the jail.
    Intermediate symlinks along the interpreter path (such as uv's minor-version symlink
    `cpython-3.12-... -> cpython-3.12.13-...`) are recreated with `--symlink` without binding their
    parent directory.
    """
    home_real = (home or Path.home()).resolve()
    forbidden = {Path("/"), Path("/etc"), Path("/tmp"), Path("/var"), Path("/run"), Path("/dev"), Path("/proc"),
                 home_real, *home_real.parents}
    raw = [base_prefix.resolve(), prefix.resolve(), code.resolve()]
    selected: list[Path] = []
    for path in raw:
        if _under_any(path, _SYSTEM_ROOTS):
            continue
        if path in forbidden:
            raise ValueError(f"refusing to bind unsafe path into voice jail: {path}")
        if not _under_any(path, selected):
            selected = [kept for kept in selected if not kept.is_relative_to(path)]
            selected.append(path)

    allowed_targets = (*_SYSTEM_ROOTS, *selected)
    symlinks: list[tuple[Path, Path]] = []
    seen_links: set[Path] = set()

    def record_symlinks(path: Path) -> None:
        cur = path
        for _ in range(16):
            # Walk ancestors top-down to catch symlinked parent dirs (e.g. uv's cpython-3.12-* link).
            built = Path("/")
            stepped = False
            for part in cur.parts[1:]:
                nxt = built / part
                if nxt.is_symlink():
                    raw_target = Path(os.readlink(nxt))
                    resolved_step = (nxt.parent / raw_target) if not raw_target.is_absolute() else raw_target
                    resolved_final = nxt.resolve()
                    if (nxt not in seen_links and nxt not in forbidden
                            and not _under_any(nxt, _SYSTEM_ROOTS) and not _under_any(nxt, selected)
                            and _under_any(resolved_final, allowed_targets)):
                        seen_links.add(nxt)
                        symlinks.append((resolved_final, nxt))
                    rest = cur.relative_to(nxt)
                    cur = resolved_step / rest if str(rest) != "." else resolved_step
                    stepped = True
                    break
                built = nxt
            if not stepped:
                break

    for candidate in (base_prefix, prefix, *( (executable,) if executable is not None else () )):
        record_symlinks(candidate)
    return selected, symlinks


def worker_argv(models: Path, *, gpu_engine: Path | None = None, readable: tuple[Path, ...] = (),
                writable: tuple[Path, ...] = ()) -> list[str]:
    """The command that starts the worker in its jail. `readable`/`writable`: extra paths, for
    tests and setup checks that play or capture audio files."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    code = Path(mei.__file__).resolve().parent.parent  # site-packages, or src/ for a development checkout
    extra_binds, extra_symlinks = _safe_jail_mounts(Path(sys.base_prefix), Path(sys.prefix), code,
                                                    Path(sys.executable))
    args = [BWRAP, *bwrap_base(),
            "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/nonexistent", "--setenv", "LANG", "C.UTF-8",
            "--setenv", "XDG_RUNTIME_DIR", runtime, "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "MEI_PERSON_HOME", str(Path.home()),  # only so diagnose() can say it can't see it
            *system_ro_binds("/etc/pipewire", "/etc/alsa", ld_cache=True),
            *base_mounts()]
    for path in extra_binds:
        args += ["--ro-bind", str(path), str(path)]
    for target, link in extra_symlinks:
        args += ["--symlink", str(target), str(link)]
    args += ["--ro-bind", str(models), str(models), "--dir", runtime,
             "--bind-try", f"{runtime}/pipewire-0", f"{runtime}/pipewire-0"]
    for path in readable:
        args += ["--ro-bind", str(path), str(path)]
    for path in writable:
        args += ["--bind", str(path), str(path)]
    if gpu_engine is not None:
        for device in NVIDIA_DEVICES:
            if os.path.exists(device):
                args += ["--dev-bind", device, device]
        args += ["--ro-bind", str(gpu_engine), str(gpu_engine)]
    return [*args, sys.executable, "-m", "mei.channels.voice.worker"]
