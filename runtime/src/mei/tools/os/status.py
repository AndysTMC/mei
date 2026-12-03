"""What `system.status` reports: battery (UPower on the system bus), disk, memory, load, uptime."""

import asyncio
import contextlib
import shutil
from pathlib import Path

from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

CALL_TIMEOUT_S = 5.0
_BATTERY_STATES = {1: "charging", 2: "discharging", 3: "empty", 4: "fully charged", 5: "pending charge",
                   6: "pending discharge"}


class SystemStatus:
    def __init__(self, home: Path) -> None:
        self._home = home
        self._bus: MessageBus | None = None

    async def read(self) -> dict:
        status: dict = {"disk": _disk(self._home), "memory": _memory(), "load": _load(), "uptime_h": _uptime_h()}
        battery = await self._battery()
        if battery is not None:
            status["battery"] = battery
        return status

    async def _battery(self) -> dict | None:
        if self._bus is None or not self._bus.connected:
            try:
                self._bus = await asyncio.wait_for(MessageBus(bus_type=BusType.SYSTEM).connect(), CALL_TIMEOUT_S)
            except (OSError, EOFError, TimeoutError):
                self._bus = None
                return None
        try:
            reply = await asyncio.wait_for(self._bus.call(Message(
                destination="org.freedesktop.UPower", path="/org/freedesktop/UPower/devices/DisplayDevice",
                interface="org.freedesktop.DBus.Properties", member="GetAll", signature="s",
                body=["org.freedesktop.UPower.Device"])), CALL_TIMEOUT_S)
        except (OSError, EOFError, TimeoutError):
            with contextlib.suppress(Exception):
                self._bus.disconnect()
            self._bus = None
            return None
        if reply.message_type == MessageType.ERROR or not reply.body:
            return None
        props = reply.body[0]
        if not props.get("IsPresent") or not props["IsPresent"].value:
            return None  # a desktop without a battery
        return {"percent": round(props["Percentage"].value), "state": _BATTERY_STATES.get(props["State"].value, "unknown")}

    def close(self) -> None:
        """Disconnect the lazy UPower system bus connection if opened."""
        if self._bus is not None:
            with contextlib.suppress(Exception):
                self._bus.disconnect()
            self._bus = None


def _disk(home: Path) -> dict:
    usage = shutil.disk_usage(home)
    return {"free_gb": round(usage.free / 1e9, 1), "total_gb": round(usage.total / 1e9, 1)}


def _memory() -> dict:
    info = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, rest = line.partition(":")
        info[key] = int(rest.split()[0]) if rest.split() else 0
    return {"available_gb": round(info.get("MemAvailable", 0) / 1e6, 1), "total_gb": round(info.get("MemTotal", 0) / 1e6, 1)}


def _load() -> float:
    return float(Path("/proc/loadavg").read_text().split()[0])


def _uptime_h() -> float:
    return round(float(Path("/proc/uptime").read_text().split()[0]) / 3600, 1)
