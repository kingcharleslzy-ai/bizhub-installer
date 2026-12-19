"""Time helpers for UTC-compatible timestamps without datetime.utcnow()."""

from datetime import UTC, datetime


def utc_now() -> datetime:
    """Return naive UTC datetime compatible with current DB schema."""
    return datetime.now(UTC).replace(tzinfo=None)
