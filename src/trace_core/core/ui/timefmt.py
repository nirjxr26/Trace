from datetime import datetime, timedelta, timezone
from typing import Any, Final

from trace_core.core.canonical import coerce_utc

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def _to_ist(dt: datetime) -> datetime:
    """Normalize any datetime to IST, assuming UTC when naive."""
    return coerce_utc(dt).astimezone(IST)


def format_india_datetime(dt: datetime | None, include_seconds: bool = True) -> str:
    """Format UTC datetime into Indian Standard Time (IST) format (DD-MM-YYYY hh:mm:ss AM/PM IST)."""
    if dt is None:
        return "-"
    ist_dt = _to_ist(dt)
    if include_seconds:
        return ist_dt.strftime("%d-%m-%Y %I:%M:%S %p IST")
    return ist_dt.strftime("%d-%m-%Y %I:%M %p IST")


def format_india_table_time(dt: datetime | None) -> str:
    """Format UTC datetime into concise Indian table format (DD-MM %I:%M %p)."""
    if dt is None:
        return "-"
    return _to_ist(dt).strftime("%d-%m %I:%M %p")


def format_ledger_time(ts: Any) -> str:
    """Compact table time for ledger rows, falling back to full datetime."""
    if not isinstance(ts, datetime):
        return "-" if ts is None else str(ts)
    return format_india_table_time(ts)


# Explicit tuple, not %b: a forensic header must read the same on every machine, and
# strftime's abbreviated month follows the process locale.
_MONTH_ABBR: Final[tuple[str, ...]] = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def format_history_date(dt: datetime | None) -> str:
    """Day plus abbreviated month for a history header: `01 Oct`. Year is dropped on
    purpose — a header listing every event does not repeat it on each row, and the full
    date stays in `--output json` and in the per-event view."""
    if dt is None:
        return "-"
    ist_dt = _to_ist(dt)
    return f"{ist_dt.day:02d} {_MONTH_ABBR[ist_dt.month - 1]}"


def format_history_clock(dt: datetime | None) -> str:
    """Wall-clock time only, no seconds and no zone: `03:49 PM`. Seconds are noise at
    history-row granularity; the exact instant stays in `--output json`."""
    if dt is None:
        return "-"
    return _to_ist(dt).strftime("%I:%M %p")


def format_utc_zulu(ts: Any) -> str:
    """UTC Zulu string for court-facing timestamps."""
    try:
        return coerce_utc(ts).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (AttributeError, TypeError, OSError) as e:
        # Only format failures land here; structlog-logged so a silently wrong
        # court-facing timestamp is at least findable after the fact.
        import structlog

        structlog.get_logger().warning("non-datetime passed to format_utc_zulu", value=repr(ts), error=str(e))
        return str(ts)
