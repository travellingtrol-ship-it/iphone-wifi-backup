"""Shared scheduler deadline and retry-backoff policy.

This module is deliberately below both persistence and runner layers:
neither layer needs to import the other to calculate persisted policy values.
"""
from __future__ import annotations

from datetime import datetime, timedelta


def attempt_deadline_at(
    attempt_started_at: datetime | None,
    deadline_hours: int,
) -> datetime | None:
    """Return the configured deadline for an attempt, or None if not started."""
    if attempt_started_at is None:
        return None
    if (
        not isinstance(attempt_started_at, datetime)
        or attempt_started_at.tzinfo is None
        or attempt_started_at.utcoffset() is None
    ):
        raise ValueError("attempt_started_at must be timezone-aware")
    if isinstance(deadline_hours, bool) or not isinstance(deadline_hours, int):
        raise ValueError("deadline_hours must be an integer")
    if deadline_hours <= 0:
        raise ValueError("deadline_hours must be positive")
    return attempt_started_at + timedelta(hours=deadline_hours)


def retry_backoff_seconds(
    failure_count: int,
    base_seconds: int,
    max_seconds: int,
) -> int:
    """Calculate the existing capped exponential retry delay.

    failure_count is the count after recording the current failure:
    1 -> base, 2 -> 2*base, 3 -> 4*base, and so on.
    """
    for name, value in (
        ("failure_count", failure_count),
        ("base_seconds", base_seconds),
        ("max_seconds", max_seconds),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer")

    if failure_count < 1:
        raise ValueError("failure_count must be at least one")
    if base_seconds <= 0:
        raise ValueError("base_seconds must be positive")
    if max_seconds < base_seconds:
        raise ValueError("max_seconds must be >= base_seconds")

    exponent = min(failure_count - 1, 30)
    return min(base_seconds * (2 ** exponent), max_seconds)


def retry_backoff_for_config(failure_count: int, config: object) -> int:
    """Apply the configured retry policy without importing BackupConfig."""
    try:
        base = getattr(config, "retry_backoff_base_seconds")
        maximum = getattr(config, "retry_backoff_max_seconds")
    except AttributeError as exc:
        raise ValueError("config does not provide retry backoff settings") from exc
    return retry_backoff_seconds(failure_count, base, maximum)


def attempt_deadline_for_config(
    attempt_started_at: datetime | None,
    config: object,
) -> datetime | None:
    """Apply the configured attempt deadline without importing BackupConfig."""
    try:
        hours = getattr(config, "attempt_deadline_hours")
    except AttributeError as exc:
        raise ValueError("config does not provide attempt_deadline_hours") from exc
    return attempt_deadline_at(attempt_started_at, hours)
