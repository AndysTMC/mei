"""Networkless jailed voice worker process (`python -m mei.channels.voice.worker`)."""

from .main import BARGE_GRACE_S, Worker

__all__ = ["BARGE_GRACE_S", "Worker"]
