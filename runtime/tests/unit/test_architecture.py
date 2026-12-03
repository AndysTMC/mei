"""Architectural invariants: acyclic Python package DAG, strict layering, and TS↔Python contract parity."""

import ast
import re
from pathlib import Path

import msgspec

from mei import protocol
from mei.domain.states import TaskState
from mei.models.providers.profiles import PROFILES

REPO_ROOT = Path(__file__).resolve().parents[3]
MEI_ROOT = REPO_ROOT / "runtime/src/mei"
SRC_ROOT = REPO_ROOT / "src"


def _python_package_edges() -> dict[str, set[str]]:
    edges: dict[str, set[str]] = {}
    for path in sorted(MEI_ROOT.rglob("*.py")):
        rel = path.relative_to(MEI_ROOT)
        pkg = rel.parts[0] if len(rel.parts) > 1 else rel.stem
        edges.setdefault(pkg, set())
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        pkg_parts = list(rel.parts[:-1])
        for node in ast.walk(tree):
            target = None
            if isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    up = node.level - 1
                    base = pkg_parts[:-up] if up else pkg_parts
                    full = [*base, *(node.module.split(".") if node.module else [])]
                    if full:
                        target = full[0]
                elif node.module and node.module.startswith("mei."):
                    target = node.module.split(".")[1]
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("mei."):
                        target = alias.name.split(".")[1]
                        if target != pkg:
                            edges[pkg].add(target)
                target = None
            if target and target != pkg:
                edges[pkg].add(target)
    return edges


def test_python_package_graph_is_acyclic():
    edges = _python_package_edges()
    color: dict[str, int] = {k: 0 for k in edges}
    cycles: list[list[str]] = []

    def dfs(node: str, stack: list[str]) -> None:
        color[node] = 1
        for nxt in sorted(edges.get(node, ())):
            state = color.get(nxt, 0)
            if state == 1:
                cycles.append([*stack[stack.index(nxt):], nxt])
            elif state == 0:
                dfs(nxt, [*stack, nxt])
        color[node] = 2

    for pkg in sorted(edges):
        if color[pkg] == 0:
            dfs(pkg, [pkg])
    assert cycles == [], f"cyclic Python package dependencies found: {cycles}"


def test_python_layering_boundaries():
    edges = _python_package_edges()
    # Final 8-pillar layering contract:
    #   channels, lifecycle -> agent -> { models, tools, guardrails, memory } -> ops -> domain
    assert edges["domain"] == set(), f"mei.domain must not import other mei packages: {edges['domain']}"
    assert edges["ops"] <= {"domain"}, f"mei.ops may only import mei.domain: {edges['ops']}"
    # Lower pillars must never import upward into agent, channels, lifecycle, or composition root.
    forbidden = {
        "memory": {"agent", "channels", "tools", "guardrails", "models", "lifecycle", "app"},
        "guardrails": {"agent", "channels", "tools", "memory", "models", "lifecycle", "app"},
        "models": {"agent", "channels", "tools", "guardrails", "memory", "lifecycle", "app"},
        "tools": {"agent", "channels", "memory", "lifecycle", "app"},
        "agent": {"channels", "lifecycle", "app"},
    }
    for pkg, disallowed in forbidden.items():
        leaked = edges.get(pkg, set()) & disallowed
        assert not leaked, f"mei.{pkg} illegally imports upward: {sorted(leaked)}"


def test_ts_python_protocol_contract_parity():
    proto_ts = (SRC_ROOT / "domain/contracts/protocol.ts").read_text(encoding="utf-8")

    # D-Bus identity and protocol major version.
    assert f"BUS_NAME = '{protocol.BUS_NAME}'" in proto_ts
    assert f"OBJECT_PATH = '{protocol.OBJECT_PATH}'" in proto_ts
    assert f"INTERFACE = '{protocol.INTERFACE}'" in proto_ts
    assert f"ERROR_PREFIX = '{protocol.ERROR_PREFIX}.'" in proto_ts
    m_ver = re.search(r"PROTOCOL_VERSION:\s*\[number,\s*number\]\s*=\s*\[(\d+),\s*(\d+)\]", proto_ts)
    assert m_ver is not None
    assert int(m_ver.group(1)) == protocol.PROTOCOL_MAJOR

    # KNOWN_EVENTS in TS and EventPayloadMap keys both match DURABLE_EVENTS | EPHEMERAL_EVENTS in Python.
    m_events = re.search(r"KNOWN_EVENTS(?:\s*:\s*[^=]+)?\s*=\s*new Set(?:<[^>]+>)?\(\[(.*?)\]\)", proto_ts, re.S)
    assert m_events is not None
    ts_events = set(re.findall(r"'([^']+)'", m_events.group(1)))
    py_events = set(protocol.DURABLE_EVENTS | protocol.EPHEMERAL_EVENTS)
    assert ts_events == py_events, f"TS/Python event drift: ts-py={ts_events - py_events}, py-ts={py_events - ts_events}"

    m_map = re.search(r"export interface EventPayloadMap\s*\{(.*?)\n\}", proto_ts, re.S)
    assert m_map is not None
    ts_payload_events = set(re.findall(r"^\s+'([^']+)':", m_map.group(1), re.M))
    assert ts_payload_events == py_events, (
        f"EventPayloadMap drift: ts-py={ts_payload_events - py_events}, py-ts={py_events - ts_payload_events}"
    )

    # TaskState union matches mei.domain.states.TaskState.
    m_states = re.search(r"export type TaskState\s*=(.*?);", proto_ts, re.S)
    assert m_states is not None
    ts_states = set(re.findall(r"'([^']+)'", m_states.group(1)))
    assert ts_states == {s.value for s in TaskState}

    # ConfigDoc top-level fields cover every field of Python Config.
    m_cfg = re.search(r"export interface ConfigDoc\s*\{(.*?)\n\}", proto_ts, re.S)
    assert m_cfg is not None
    ts_cfg_fields = set(re.findall(r"^\s+([a-z_]+)\??:", m_cfg.group(1), re.M))
    py_cfg_fields = {f.name for f in msgspec.structs.fields(protocol.Config)}
    assert ts_cfg_fields == py_cfg_fields, f"Config drift: ts-py={ts_cfg_fields - py_cfg_fields}, py-ts={py_cfg_fields - ts_cfg_fields}"


def test_ts_python_provider_profile_parity():
    profiles_ts = (SRC_ROOT / "domain/state/providers.ts").read_text(encoding="utf-8")
    # Match: profile('id', 'Label', 'type', 'auth'[, { ... }])
    entries: dict[str, tuple[str, str, str, bool, tuple[str, ...]]] = {}
    for m in re.finditer(
        r"profile\(\s*'([^']+)'\s*,\s*'([^']+)'\s*,\s*'([^']+)'\s*,\s*'([^']+)'(?:\s*,\s*\{([^}]*)\})?\s*\)",
        profiles_ts,
        re.S,
    ):
        pid, label, ptype, auth, opts = m.groups()
        opts = opts or ""
        selectable = "selectable: false" not in opts
        m_aliases = re.search(r"aliases:\s*\[([^\]]*)\]", opts)
        aliases = tuple(re.findall(r"'([^']+)'", m_aliases.group(1))) if m_aliases else ()
        entries[pid] = (label, ptype, auth, selectable, aliases)

    expected = {
        pid: (p.label, p.type, p.auth, p.selectable, tuple(p.aliases))
        for pid, p in PROFILES.items()
    }
    assert entries == expected, f"TS/Python provider catalog drift:\nTS={entries}\nPY={expected}"


def test_raw_sql_lives_only_in_store():
    """All SQL statements must be encapsulated inside `mei.memory.store` (never leaked into core/voice/setup/legacy)."""
    sql_re = re.compile(r"\b(SELECT|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b")
    offenders: list[str] = []
    for path in sorted(MEI_ROOT.rglob("*.py")):
        rel = path.relative_to(MEI_ROOT)
        if rel.parts[:2] == ("memory", "store"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
                "execute", "read", "read_one", "read_must"
            ):
                if node.args and isinstance(node.args[0], (ast.Constant, ast.JoinedStr)):
                    snippet = ast.unparse(node.args[0])
                    if sql_re.search(snippet):
                        offenders.append(f"{rel}:{node.lineno}: {snippet[:80]}")
    assert offenders == [], "raw SQL leaked outside mei.memory.store:\n" + "\n".join(offenders)


def test_documentation_links_exist_on_disk():
    """Every repo-relative markdown link in primary docs must resolve to an existing file or directory."""
    docs = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "CONTRIBUTING.md",
        REPO_ROOT / "docs/architecture/architecture.md",
        REPO_ROOT / "docs/architecture/coding-standards.md",
        REPO_ROOT / "docs/architecture/system-map.md",
        REPO_ROOT / "docs/architecture/request-lifecycle.md",
        REPO_ROOT / "docs/architecture/security-model.md",
        REPO_ROOT / "docs/reference/ipc-protocol.md",
        REPO_ROOT / "docs/reference/database-schema.md",
    ]
    missing: list[str] = []
    link_re = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
    for doc in docs:
        text = doc.read_text(encoding="utf-8")
        for target in link_re.findall(text):
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            clean = target.split("#", 1)[0]
            if not clean:
                continue
            resolved = (doc.parent / clean).resolve()
            if not resolved.exists():
                missing.append(f"{doc.relative_to(REPO_ROOT)} -> {target}")
    assert missing == [], "broken documentation links:\n" + "\n".join(missing)


def test_ipc_reference_covers_every_method_auth_tier_and_event():
    """docs/reference/ipc-protocol.md must document every D-Bus method, its exact AuthTier, sync/async mode, and every event."""
    import inspect

    from mei.channels.dbus.handlers import chat, computer, config, memory, voice
    from mei.channels.dbus.handlers.base import AuthTier

    class _DummyCtx:
        pass

    ctx = _DummyCtx()
    routes = {
        **chat.routes(ctx, "0.1.0"),  # type: ignore[arg-type]
        **config.routes(ctx),         # type: ignore[arg-type]
        **memory.routes(ctx),         # type: ignore[arg-type]
        **voice.routes(ctx),          # type: ignore[arg-type]
        **computer.routes(ctx),       # type: ignore[arg-type]
    }
    ipc_doc = (REPO_ROOT / "docs/reference/ipc-protocol.md").read_text(encoding="utf-8")

    documented = {
        name: (tier, mode)
        for name, tier, mode in re.findall(
            r"^\|\s*`([A-Z][A-Za-z0-9]+)`\s*\|\s*`([a-z_]+)`\s*\|\s*(sync|async)\s*\|",
            ipc_doc,
            re.M,
        )
    }
    actual = {
        name: (
            route.auth.value,
            "async"
            if inspect.iscoroutinefunction(route.handler) or route.auth in (AuthTier.SHELL_ONLY, AuthTier.INPUT_GATED)
            else "sync",
        )
        for name, route in routes.items()
    }
    assert documented == actual, (
        f"IPC method/auth/mode doc drift:\n"
        f"missing={set(actual) - set(documented)}\n"
        f"extra={set(documented) - set(actual)}\n"
        f"mismatch={ {k: (documented.get(k), v) for k, v in actual.items() if documented.get(k) != v} }"
    )

    documented_events = set(re.findall(r"^\|\s*`([a-z]+\.[a-z_]+)`\s*\|", ipc_doc, re.M))
    actual_events = set(protocol.DURABLE_EVENTS | protocol.EPHEMERAL_EVENTS)
    assert documented_events == actual_events, (
        f"IPC event doc drift: missing={actual_events - documented_events}, extra={documented_events - actual_events}"
    )


def test_doc01_database_schema_reference_matches_migrations():
    """DOC-01: database-schema.md must document `meta.schema_version` and match `len(MIGRATIONS)`."""
    from mei.memory.store.migrations import MIGRATIONS

    schema_doc = (REPO_ROOT / "docs/reference/database-schema.md").read_text(encoding="utf-8")
    assert "meta.schema_version" in schema_doc
    assert f"Current Version: {len(MIGRATIONS)}" in schema_doc


def test_ops03_bwrap_fd_bind_capability_probe(tmp_path):
    """OPS-03: bwrap_supports_fd_binds detects --ro-bind-fd/--bind-fd support rather than bare executable presence."""
    from mei.tools.sandbox.builder import bwrap_supports_fd_binds

    old_bwrap = tmp_path / "bwrap-old"
    old_bwrap.write_text("#!/bin/sh\necho 'usage: bwrap --ro-bind SRC DEST'\n", encoding="utf-8")
    old_bwrap.chmod(0o755)
    new_bwrap = tmp_path / "bwrap-new"
    new_bwrap.write_text("#!/bin/sh\necho 'usage: bwrap --ro-bind-fd FD DEST --bind-fd FD DEST'\n", encoding="utf-8")
    new_bwrap.chmod(0o755)

    bwrap_supports_fd_binds.cache_clear()
    assert bwrap_supports_fd_binds(str(old_bwrap)) is False
    assert bwrap_supports_fd_binds(str(new_bwrap)) is True
    assert bwrap_supports_fd_binds(str(tmp_path / "missing")) is False


def test_every_runtime_python_module_has_module_docstring():
    """Standardized documentation: every Python module under runtime/src/mei/ declares a module docstring."""
    missing: list[str] = []
    for path in sorted(MEI_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if not ast.get_docstring(tree):
            missing.append(str(path.relative_to(MEI_ROOT)))
    assert missing == [], f"Python modules missing module docstring: {missing}"


def test_voice_package_uses_clean_nested_structure():
    """Keep channels/voice organized into cohesive subpackages rather than accumulating flat files."""
    voice_root = MEI_ROOT / "channels/voice"
    top_py = {p.name for p in voice_root.glob("*.py")}
    assert top_py == {"__init__.py", "cloud.py", "controller.py", "jail.py", "state.py", "wire.py"}
    subpkgs = {p.name for p in voice_root.iterdir() if p.is_dir() and not p.name.startswith("__")}
    assert subpkgs == {"audio", "models", "text", "worker"}


def test_dbus_handlers_delegate_auth_to_middleware():
    """SHELL_ONLY and INPUT_GATED handlers rely on centralized AuthMiddleware rather than duplicating inner checks."""
    handlers_dir = MEI_ROOT / "channels/dbus/handlers"
    for name in ("chat.py", "voice.py", "computer.py"):
        text = (handlers_dir / name).read_text(encoding="utf-8")
        assert "require_shell(" not in text, f"duplicated require_shell check in {name}"
        assert "check_input_caller(" not in text, f"duplicated check_input_caller check in {name}"


def test_no_stale_pre_v2_module_paths_in_runtime_source():
    """Runtime source files must not reference retired pre-v2 module or frontend paths."""
    stale_tokens = (
        "src/providers/",
        "src/utils/",
        "src/ui/",
        "mei.ipc.",
        "mei.core.",
        "mei.store.",
        "mei.policy.",
        "mei.capabilities.",
        "mei.voice.",
    )
    offenders: list[str] = []
    for path in sorted(MEI_ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for token in stale_tokens:
            if token in text:
                offenders.append(f"{path.relative_to(MEI_ROOT)} references {token!r}")
    assert offenders == [], "stale pre-v2 path references found:\n" + "\n".join(offenders)


def test_package_inits_do_not_shadow_submodules():
    """Package `__init__.py` re-exports must never shadow sibling submodule or subpackage names."""
    shadowed: list[str] = []
    for init in sorted(MEI_ROOT.rglob("__init__.py")):
        pkg_dir = init.parent
        submods = {p.stem for p in pkg_dir.glob("*.py") if p.name != "__init__.py"}
        submods |= {p.name for p in pkg_dir.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
        tree = ast.parse(init.read_text(encoding="utf-8"), filename=str(init))
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if bound in submods:
                        shadowed.append(f"{init.relative_to(MEI_ROOT)}: `{bound}` shadows sibling module")
    assert shadowed == [], "package __init__.py re-exports shadow sibling modules:\n" + "\n".join(shadowed)
