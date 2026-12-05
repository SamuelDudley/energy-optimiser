"""Time handling: NEM time, local time, UTC conversions.

NEM time is always UTC+10 (no DST). Local time is the household's clock,
`[site] timezone` in the config (default Australia/Canberra: UTC+10 AEST
in winter, UTC+11 AEDT in summer). All storage and arithmetic is UTC;
local time only answers household-clock questions (half-hour of day,
weekday, local deadlines).
"""

from __future__ import annotations

import zoneinfo
from datetime import UTC, datetime

DEFAULT_LOCAL_TIMEZONE = "Australia/Canberra"
NEM_TZ = zoneinfo.ZoneInfo("Australia/Brisbane")  # UTC+10, no DST
UTC = UTC

_local_tz = zoneinfo.ZoneInfo(DEFAULT_LOCAL_TIMEZONE)


def set_local_timezone(name: str) -> None:
    """Set the household's clock. `load_config` calls this from `[site]`."""
    global _local_tz
    try:
        _local_tz = zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone {name!r}") from exc


def local_tz() -> zoneinfo.ZoneInfo:
    return _local_tz


def now_utc() -> datetime:
    return datetime.now(UTC)


def now_local() -> datetime:
    return datetime.now(_local_tz)


def nem_to_utc(nem_dt: datetime) -> datetime:
    """Convert NEM time (UTC+10) to UTC."""
    if nem_dt.tzinfo is None:
        nem_dt = nem_dt.replace(tzinfo=NEM_TZ)
    return nem_dt.astimezone(UTC)


def nem_to_local(nem_dt: datetime) -> datetime:
    """Convert NEM time to local time."""
    utc = nem_to_utc(nem_dt)
    return utc.astimezone(_local_tz)


def local_to_utc(local_dt: datetime) -> datetime:
    """Convert local time to UTC."""
    if local_dt.tzinfo is None:
        local_dt = local_dt.replace(tzinfo=_local_tz)
    return local_dt.astimezone(UTC)


def utc_to_local(utc_dt: datetime) -> datetime:
    """Convert UTC to local time."""
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=UTC)
    return utc_dt.astimezone(_local_tz)


def local_hour_to_utc_hour(local_hour: int, reference_date: datetime | None = None) -> int:
    """Convert a local hour (e.g. 17 for 5pm) to UTC hour for today.

    This changes with DST — 17:00 AEST = 07:00 UTC, but 17:00 AEDT = 06:00 UTC.
    """
    if reference_date is None:
        reference_date = now_local()
    local_dt = reference_date.replace(hour=local_hour, minute=0, second=0, microsecond=0)
    if local_dt.tzinfo is None:
        local_dt = local_dt.replace(tzinfo=_local_tz)
    return local_dt.astimezone(UTC).hour


def snap_to_interval(dt: datetime, interval_minutes: int = 5) -> datetime:
    """Snap a datetime to the nearest interval boundary."""
    total_minutes = dt.hour * 60 + dt.minute
    snapped = (total_minutes // interval_minutes) * interval_minutes
    return dt.replace(
        hour=snapped // 60,
        minute=snapped % 60,
        second=0,
        microsecond=0,
    )


def slot_index(dt: datetime) -> int:
    """Convert a datetime to a local 30-minute slot index (0–47).

    Aware times are converted to local; naive times are taken as local.
    """
    local = dt.astimezone(_local_tz) if dt.tzinfo is not None else dt
    return local.hour * 2 + local.minute // 30


def parse_iso(s: str) -> datetime:
    """Parse an ISO 8601 datetime string to UTC."""
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)
