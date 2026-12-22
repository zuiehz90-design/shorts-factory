"""UTC time helpers.

All timestamps stored in SQLite are fixed-width ISO-8601 UTC strings
(``YYYY-MM-DDTHH:MM:SS.mmmZ``) so lexical ordering matches chronological
ordering.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Naive datetimes are not allowed; use timezone-aware UTC datetimes.")
    return (
        value.astimezone(UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def add_seconds(value: datetime, seconds: float) -> datetime:
    return value + timedelta(seconds=seconds)
