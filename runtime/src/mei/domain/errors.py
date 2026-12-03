"""Shared domain error hierarchy.

Zero-dependency leaf module: concrete pillars inherit from these errors so callers can handle
failures uniformly without importing sibling implementations.
"""

from .states import InvalidTransition
from .types import CapabilityError


class MeiError(Exception):
    """Base domain error for Mei runtime failures."""


class SecretStoreError(MeiError):
    """Base error raised when accessing the OS keyring or secret store fails."""


class KeyringLockedError(SecretStoreError):
    """The OS keyring exists and is reachable, but locked and awaiting user unlock."""


class KeyringUnavailableError(SecretStoreError):
    """The OS keyring service is missing, unreachable, or could not complete the request."""


__all__ = [
    "CapabilityError",
    "InvalidTransition",
    "KeyringLockedError",
    "KeyringUnavailableError",
    "MeiError",
    "SecretStoreError",
]
