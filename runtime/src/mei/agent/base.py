"""Event publishing contract for Mei's agent orchestration pillar (`EventPublisher`)."""

from typing import Protocol

from mei.protocol import Envelope


class EventPublisher(Protocol):
    """Publishes committed durable events and ephemeral streaming deltas to subscribers."""

    def publish(self, events: list[Envelope]) -> None:
        """Broadcast committed durable events in sequence order."""
        ...

    def publish_ephemeral(self, event: Envelope) -> None:
        """Broadcast an ephemeral (non-persisted) event such as a token delta."""
        ...


__all__ = ["EventPublisher"]
