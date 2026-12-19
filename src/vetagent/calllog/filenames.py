"""What a UCM recording's file name says about the call, and which month folders to scan.

Ported from call-log's ingest/filename_parser.py. Pure functions, no file or database access.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NO_CALLERID = "2147483647"  # what the UCM writes as party A when there is no caller ID (an internal transfer leg)
ISO = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class ParsedName:
    remote_number: str | None = None  # the outside party, whichever way the call went
    extension: str | None = None
    started_at: str | None = None  # ISO 8601 UTC
    direction: str | None = None  # inbound | outbound | internal_transfer; None if the name didn't match


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime(ISO)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _timestamp(raw: str, fmt: str, tz: ZoneInfo) -> str | None:
    try:
        if fmt == "unix_epoch":
            if not raw.isdigit():
                return None
            dt = datetime.fromtimestamp(int(raw), tz=timezone.utc)
        else:
            dt = datetime.strptime(raw, fmt).replace(tzinfo=tz).astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return dt.strftime(ISO)


def parse_filename(name: str, regex: str, timestamp_format: str, tz: ZoneInfo) -> ParsedName:
    """Never raises: a name that doesn't match gives an empty ParsedName, and the file is still transcribed."""
    m = re.match(regex, name)
    if m is None:
        return ParsedName()
    g = m.groupdict()
    a, b = g.get("party_a"), g.get("party_b")
    if a is None or b is None:
        return ParsedName()
    started = _timestamp(g["timestamp"], timestamp_format, tz) if g.get("timestamp") else None
    if a.startswith("+"):
        return ParsedName(a, b, started, "inbound")
    if a == NO_CALLERID:
        return ParsedName(None, b, started, "internal_transfer")
    return ParsedName(b, a, started, "outbound")


def digits(number: str | None) -> str | None:
    if number is None:
        return None
    return "".join(c for c in number if c.isdigit())


def _shift_month(dt: datetime, months: int) -> datetime:
    total = dt.year * 12 + dt.month - 1 + months
    return dt.replace(year=total // 12, month=total % 12 + 1, day=1, hour=0, minute=0, second=0, microsecond=0)


def live_months(now_local: datetime, fmt: str, grace_hours: float) -> list[str]:
    """This month's folder, plus last month's during the first hours of a month (calls that ran over midnight)."""
    months = [now_local.strftime(fmt)]
    month_start = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if now_local - month_start < timedelta(hours=grace_hours):
        months.insert(0, _shift_month(now_local, -1).strftime(fmt))
    return months


def backfill_months(now_local: datetime, fmt: str, count: int) -> list[str]:
    """The (count - 1) months before this one, newest first. count <= 1 means no backfill."""
    return [_shift_month(now_local, -i).strftime(fmt) for i in range(1, max(count, 1))]
