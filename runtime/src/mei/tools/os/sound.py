"""Volume through PipeWire's `wpctl`: the default output's, or the microphone's (its capture level).
And which microphones and speakers there are, from `pw-dump`, which reads the graph and opens no audio."""

import json
import re

from .pipewire import MEI_ECHO_PREFIX as MEI_NODES, PW_DUMP, parse_audio_devices
from .run import ToolFailed, checked

WPCTL = "/usr/bin/wpctl"
SINK = "@DEFAULT_AUDIO_SINK@"
SOURCE = "@DEFAULT_AUDIO_SOURCE@"
_VOLUME = re.compile(r"Volume:\s*([0-9.]+)(\s*\[MUTED\])?")


class Wpctl:
    def __init__(self, tool: str = WPCTL, node: str = SINK) -> None:
        self._tool = tool
        self._node = node

    async def get(self) -> tuple[int, bool]:
        """(percent, muted)."""
        out = await checked([self._tool, "get-volume", self._node])
        match = _VOLUME.search(out)
        if not match:
            raise ToolFailed(f"wpctl: unexpected output {out.strip()!r}")
        return round(float(match.group(1)) * 100), bool(match.group(2))

    async def set(self, percent: int, muted: bool) -> None:
        await checked([self._tool, "set-volume", "-l", "1.0", self._node, f"{max(0, min(100, percent)) / 100:.2f}"])
        await checked([self._tool, "set-mute", self._node, "1" if muted else "0"])


async def audio_devices(tool: str = PW_DUMP) -> dict[str, list[dict]]:
    """{"mics": [...], "outputs": [...]}, each {"id", "name", "label"}: `name` is the node name the
    voice settings keep (ids change between sessions), `label` what the person sees."""
    try:
        graph = json.loads(await checked([tool]))
    except ValueError:
        raise ToolFailed("pw-dump: unexpected output") from None
    return parse_audio_devices([o for o in graph if isinstance(o, dict)] if isinstance(graph, list) else [],
                               exclude_prefix=MEI_NODES)
