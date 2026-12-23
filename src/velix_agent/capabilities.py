"""Shared capability vocabulary used by execution layers."""

from enum import StrEnum


class CapabilityStatus(StrEnum):
    """A capability's support status, independent of execution success."""

    SUPPORTED = "SUPPORTED"
    PARTIALLY_SUPPORTED = "PARTIALLY_SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    NOT_AVAILABLE = "NOT_AVAILABLE"
    # Compatibility alias used by the pre-normalization runtime API.
    UNAVAILABLE = "NOT_AVAILABLE"

    @property
    def usable(self) -> bool:
        """Whether a caller may require this capability as fully enforced."""
        return self is CapabilityStatus.SUPPORTED


def normalize_status(value: CapabilityStatus | str) -> CapabilityStatus:
    """Convert legacy string statuses and runtime aliases to the shared enum."""
    if isinstance(value, CapabilityStatus):
        return value
    if value == "UNAVAILABLE":  # legacy RuntimeStatus spelling
        return CapabilityStatus.NOT_AVAILABLE
    return CapabilityStatus(value)
