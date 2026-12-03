"""In-process event fanout (`EventBus`) forwarding engine events to channels (D-Bus, voice)."""

from mei.agent.base import EventPublisher
from mei.protocol import Envelope


class EventBus:
    """Forwards durable and ephemeral envelopes to one or more downstream `EventPublisher` sinks."""

    def __init__(self, *sinks: EventPublisher) -> None:
        self._sinks = sinks

    def publish(self, events: list[Envelope]) -> None:
        for sink in self._sinks:
            sink.publish(events)

    def publish_ephemeral(self, event: Envelope) -> None:
        for sink in self._sinks:
            sink.publish_ephemeral(event)
