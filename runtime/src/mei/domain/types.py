"""Domain value types shared by policy, capabilities, desktop adapters, and core.

Zero-dependency leaf (only depends on `mei.domain.states` and `msgspec`).
"""

from dataclasses import dataclass
from typing import Literal

import msgspec

from .states import Disposition


class Effects(msgspec.Struct, frozen=True, kw_only=True):
    mutates: Literal["no", "local", "external", "unknown"] = "no"
    undo: Literal["n/a", "recorded", "none"] = "n/a"  # "recorded" only when an undo record is really kept
    visibility: Literal["private", "others"] = "private"  # can other people see the result?
    disclosure: Literal["none", "local", "off_machine"] = "none"  # does data move somewhere new?
    loses_data: bool = False  # can it destroy data without an undo?


READ_ONLY = Effects()
LOCAL_UNDOABLE = Effects(mutates="local", undo="recorded")


class DisclosureScope(msgspec.Struct, frozen=True, kw_only=True):
    """Structured off-machine disclosure facts keeping tool egress separate from cloud-model content.

    - `tool_off_machine`: the capability itself transmits data off this computer (e.g. `shell.run(network=True)`).
    - `content`: read file/command output will be sent to `provider_id` (a cloud model).
    - `screen`: screen observation will be sent to `provider_id` (a cloud model).
    - `cloud`: whether the active provider is off-machine.
    - `provider_id` / `provider_label`: the exact cloud provider authorized for `content`/`screen`.
    - `cloud_files`: the privacy setting in effect when the disclosure was evaluated.
    """

    tool_off_machine: bool = False
    content: bool = False
    screen: bool = False
    cloud: bool = False
    provider_id: str = ""
    provider_label: str = ""
    cloud_files: str = ""

    @property
    def any_disclosure(self) -> bool:
        """True if either tool egress or cloud-model content/screen leaves this computer."""
        return self.tool_off_machine or self.content or self.screen

    def allows_model_content(self, provider_id: str) -> bool:
        """True only when this scope explicitly authorized sending read content to `provider_id`."""
        return bool(self.cloud and self.content and self.provider_id and self.provider_id == provider_id)

    @classmethod
    def from_card(cls, card: dict | None) -> "DisclosureScope":
        """Extract a `DisclosureScope` from a stored approval card (fails closed on missing fields)."""
        disc = card.get("disclosure") if isinstance(card, dict) else None
        if not isinstance(disc, dict):
            return cls()
        cloud = bool(disc.get("cloud"))
        provider_id = str(disc.get("provider_id") or "") if cloud else ""
        return cls(
            tool_off_machine=bool(disc.get("tool_off_machine")),
            content=bool(cloud and disc.get("content") and provider_id),
            screen=bool(cloud and disc.get("screen") and provider_id),
            cloud=cloud,
            provider_id=provider_id,
            provider_label=str(disc.get("provider_label") or "") if cloud else "",
            cloud_files=str(disc.get("cloud_files") or "") if cloud else "",
        )


class Resource(msgspec.Struct, frozen=True, kw_only=True):
    """Something an action touches: an absolute path, an app id, or a `schema key` setting."""

    kind: Literal["path", "app", "setting", "memory", "screen"]
    value: str
    access: Literal["read", "write"]
    role: str = ""  # which parameter it came from ("source", "destination"), for the approval card
    # Words that name it when a person says them: an app's name ("Files"), a setting's ("dark mode").
    aliases: tuple[str, ...] = ()


DataClass = Literal["none", "metadata", "file_content", "clipboard", "settings", "memory", "screen", "history"]
# What others wrote, where instructions hide: reading it (untrusted) taints the task (§18.4), and the
# policy weighs a path against it as content rather than as a name in a listing.
CONTENT_CLASSES = frozenset({"file_content", "clipboard", "screen", "history"})
# changed: what policy judged isn't what the path leads to any more (a folder on the way became a link).
ErrorClass = Literal["", "invalid", "not_found", "exists", "permission", "unavailable", "failed", "timeout", "changed"]

# A resource value standing for the conversation's workspace, which `resources()` can't name (it
# doesn't know the conversation); the decision step puts the real path in its place.
WORKSPACE = "{workspace}"


class ActionResult(msgspec.Struct, kw_only=True):
    ok: bool
    observation: str  # what the model sees, already bounded
    summary: str = ""  # one line for the person ("Moved invoice.pdf to Invoices/2026")
    error_class: ErrorClass = ""
    undo: dict | None = None  # the capability's own record of how to reverse it
    data_class: DataClass = "metadata"  # what kind of data the observation holds (§13.5)
    trust: Literal["trusted", "untrusted"] = "trusted"  # untrusted: content others could have written
    sources: list[str] = msgspec.field(default_factory=list)  # paths whose content is in the observation
    # Internal disclosure provenance, not part of ActionView. None: older/untracked result; []: no memory text.
    memory_ids: list[str] | None = None
    # Internal too: the tasks and assistant messages whose replies the observation quotes (history.search).
    # None: older or not a quote. Local and unknown-origin assistant replies stay off cloud models (decision 0042).
    from_tasks: list[str] | None = None
    from_messages: list[str] | None = None
    images: list[str] = msgspec.field(default_factory=list)  # base64 PNGs (desktop.observe's picture)
    # Set: a step only the person may do (a password field). The task waits for them to say it's done.
    handoff: str = ""
    # True when the action targeted a sensitive/password input and proposed text must be scrubbed (SEC-07).
    redact_input: bool = False
    # Optional explicit effect certainty ("none" for proven pre-effect refusals, "confirmed", "unknown").
    # None lets the loop derive it conservatively (CONFIRMED on ok, UNKNOWN on failed mutating action).
    disposition: Disposition | None = None


class CheckResult(msgspec.Struct, frozen=True, kw_only=True):
    """A capability's postcondition, or a task criterion's check (§8.5)."""

    status: Literal["passed", "failed", "unverifiable"]
    detail: str = ""


@dataclass(frozen=True)
class Availability:
    ok: bool
    reason: str = ""

    @classmethod
    def unavailable(cls, reason: str) -> "Availability":
        return cls(False, reason)


AVAILABLE = Availability(True)


class CapabilityError(Exception):
    """A capability refused or failed in a way the model should hear about."""

    def __init__(self, error_class: ErrorClass, message: str, *, disposition: Disposition | None = None) -> None:
        super().__init__(message)
        self.error_class: ErrorClass = error_class
        self.message = message
        self.disposition = disposition
