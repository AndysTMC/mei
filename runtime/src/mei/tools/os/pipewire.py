"""Shared PipeWire graph inspection via `pw-dump` (opens no audio devices).

Single source of truth used by `mei/tools/os/sound.py`, `mei/channels/voice/audio/pipewire.py`, and `mei/channels/voice/audio/mic_users.py`.
"""

import asyncio
import json

PW_DUMP = "/usr/bin/pw-dump"
# Mei's own echo canceller's source, present while Mei talks (decision 0024): never shown as a mic.
MEI_ECHO_PREFIX = "mei.echo-cancel."
EAR_FORMS = frozenset({"headphone", "headset", "hands-free", "handset"})
EAR_PORTS = frozenset({"headphones", "headset", "earpiece", "handset"})


async def dump_graph(tool: str = PW_DUMP, *, timeout: float = 2.0) -> list[dict]:
    """Run `pw-dump` once and return its list of graph objects, or raise ValueError/OSError/TimeoutError."""
    proc = await asyncio.create_subprocess_exec(
        tool, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        raise ValueError(f"pw-dump exited with {proc.returncode}")
    parsed = json.loads(out)
    if not isinstance(parsed, list):
        raise ValueError("pw-dump: unexpected output")
    return [o for o in parsed if isinstance(o, dict)]


def parse_audio_devices(graph: list[dict], *, exclude_prefix: str = MEI_ECHO_PREFIX) -> dict[str, list[dict]]:
    """{"mics": [...], "outputs": [...]}, each {"id", "name", "label"}."""
    found: dict[str, list[dict]] = {"mics": [], "outputs": []}
    for obj in graph:
        props = (obj.get("info") or {}).get("props") or {}
        kind = str(props.get("media.class", ""))
        key = "mics" if kind.startswith("Audio/Source") else "outputs" if kind.startswith("Audio/Sink") else ""
        name = props.get("node.name")
        if obj.get("type") != "PipeWire:Interface:Node" or not key or not isinstance(name, str) \
                or (exclude_prefix and name.startswith(exclude_prefix)):
            continue
        found[key].append({"id": obj.get("id"), "name": name,
                           "label": str(props.get("node.description") or props.get("node.nick") or name)})
    return found


def into_ears(dump: list, output: str = "") -> bool:
    """Does `output` ("" for the default sink) play into earphones or a headset? Anything unknown
    counts as speakers (safer default for echo cancellation)."""
    items = [o for o in dump if isinstance(o, dict)]
    if not output:
        defaults = (o for o in items if o.get("type", "").endswith("Metadata")
                    and (o.get("props") or {}).get("metadata.name") == "default")
        output = next((m["value"].get("name", "") for d in defaults for m in d.get("metadata") or []
                       if m.get("key") == "default.audio.sink" and isinstance(m.get("value"), dict)), "")
    nodes = {o.get("id"): (o.get("info") or {}) for o in items if o.get("type", "").endswith("Node")}
    sink = next((info for info in nodes.values() if (info.get("props") or {}).get("node.name") == output), None)
    if sink is None:
        return False
    props = sink.get("props") or {}
    device = next((o.get("info") or {} for o in items if o.get("type", "").endswith("Device")
                   and o.get("id") == props.get("device.id")), {})
    if (props.get("device.form-factor") or (device.get("props") or {}).get("device.form-factor")) in EAR_FORMS:
        return True
    for route in (device.get("params") or {}).get("Route") or []:
        if route.get("direction") == "Output" and props.get("card.profile.device") in (route.get("devices") or []):
            info = route.get("info") or []
            pairs = dict(zip(info[1::2], info[2::2], strict=False))  # [count, key, value, key, value, …]
            return pairs.get("port.type") in EAR_PORTS
    return False


async def output_into_ears(output: str = "", tool: str = PW_DUMP) -> bool:
    """Ask PipeWire whether `output` ("" for default) plays into earphones/headset. False on error."""
    try:
        return into_ears(await dump_graph(tool), output)
    except (OSError, TimeoutError, ValueError, AttributeError, TypeError):
        return False
