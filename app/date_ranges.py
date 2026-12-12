"""
Shared date-range vocabulary for every admin report (executive, reports,
analytics, and anything added after them) - replaces the 3 near-duplicate
"7d/30d/90d" RANGE_DAYS dicts that used to live separately in admin.py and
admin_analytics.py, each supporting a different, inconsistent subset of
ranges. One canonical key list, one resolver, used everywhere so a staff
member sees the same range vocabulary (and gets the same answer for
"Month to Date") no matter which report they're on.

`resolve_range()` returns a half-open [start, end) UTC window - `end` is
exclusive so a day boundary is never double-counted between adjacent
ranges. Callers that need a "vs. previous period" comparison (as most of
these reports do) get it via `previous_window()`, which reuses whatever
window length the selected range actually produced rather than assuming a
fixed day count - this keeps "Month to Date" comparisons meaningful (its
length changes every day of the month) instead of only working for the
fixed-length ranges.
"""

from datetime import date, datetime, time, timedelta, timezone

from fastapi import HTTPException

from app.security import utcnow

# Display order matches the reference date-range dropdown this was modeled
# on - staff scanning the list see short/recent ranges first, calendar
# "to date" ranges last, "Custom Date" always last as an escape hatch.
RANGE_OPTIONS = [
    ("today", "Today"),
    ("yesterday", "Yesterday"),
    ("last_7d", "Last 7 Days"),
    ("last_7d_excl_today", "Last 7 Days (excluding today)"),
    ("last_14d", "Last 14 Days"),
    ("last_21d", "Last 21 Days"),
    ("last_30d", "Last 30 Days"),
    ("last_90d", "Last 90 Days"),
    ("last_week", "Last Week"),
    ("last_month", "Last Month"),
    ("last_quarter", "Last Quarter"),
    ("last_365d", "Last 365 Days"),
    ("week_to_date", "Week to Date"),
    ("month_to_date", "Month to Date"),
    ("quarter_to_date", "Quarter to Date"),
    ("year_to_date", "Year to Date"),
    ("custom", "Custom Date"),
]
RANGE_KEYS = [key for key, _label in RANGE_OPTIONS]
RANGE_LABELS = dict(RANGE_OPTIONS)

# For FastAPI Query(..., pattern=...) validation - built once here so every
# router importing this shares one regex instead of hand-copying the key
# list into a pattern string (that's exactly how "7d|30d|90d" drifted into
# 3 slightly different versions before this module existed).
RANGE_PATTERN = "^(" + "|".join(RANGE_KEYS) + ")$"


def _day_start(dt: datetime) -> datetime:
    return datetime.combine(dt.date(), time.min, tzinfo=timezone.utc)


def _quarter_start(d: date) -> date:
    return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)


def _add_months(d: date, months: int) -> date:
    total = (d.year * 12 + (d.month - 1)) + months
    return date(total // 12, total % 12 + 1, 1)


def resolve_range(range_key: str, custom_start: date | None = None, custom_end: date | None = None) -> tuple[datetime, datetime]:
    """Returns (start, end) as tz-aware UTC datetimes, end exclusive."""
    now = utcnow()
    today = _day_start(now)

    if range_key == "today":
        return today, now
    if range_key == "yesterday":
        return today - timedelta(days=1), today
    if range_key == "last_7d":
        return now - timedelta(days=7), now
    if range_key == "last_7d_excl_today":
        return today - timedelta(days=7), today
    if range_key == "last_14d":
        return now - timedelta(days=14), now
    if range_key == "last_21d":
        return now - timedelta(days=21), now
    if range_key == "last_30d":
        return now - timedelta(days=30), now
    if range_key == "last_90d":
        return now - timedelta(days=90), now
    if range_key == "last_365d":
        return now - timedelta(days=365), now
    if range_key == "last_week":
        # ISO week (Monday-Sunday) immediately before the current one.
        this_week_start = today - timedelta(days=today.weekday())
        return this_week_start - timedelta(days=7), this_week_start
    if range_key == "last_month":
        this_month_start = today.replace(day=1)
        last_month_start = _add_months(this_month_start.date(), -1)
        return _day_start(datetime.combine(last_month_start, time.min, tzinfo=timezone.utc)), this_month_start
    if range_key == "last_quarter":
        this_quarter_start = _quarter_start(today.date())
        last_quarter_start = _add_months(this_quarter_start, -3)
        return _day_start(datetime.combine(last_quarter_start, time.min, tzinfo=timezone.utc)), _day_start(
            datetime.combine(this_quarter_start, time.min, tzinfo=timezone.utc)
        )
    if range_key == "week_to_date":
        return today - timedelta(days=today.weekday()), now
    if range_key == "month_to_date":
        return today.replace(day=1), now
    if range_key == "quarter_to_date":
        return _day_start(datetime.combine(_quarter_start(today.date()), time.min, tzinfo=timezone.utc)), now
    if range_key == "year_to_date":
        return today.replace(month=1, day=1), now
    if range_key == "custom":
        if not custom_start or not custom_end:
            raise HTTPException(status_code=422, detail="range_start and range_end are required when range=custom")
        if custom_end < custom_start:
            raise HTTPException(status_code=422, detail="range_end cannot be before range_start")
        start = datetime.combine(custom_start, time.min, tzinfo=timezone.utc)
        end = datetime.combine(custom_end + timedelta(days=1), time.min, tzinfo=timezone.utc)
        return start, min(end, now) if end > now else end

    raise HTTPException(status_code=422, detail=f"Unknown range '{range_key}'")


def previous_window(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """Same-length window immediately before `start` - the comparison basis
    for every "vs. previous period" delta on these reports, regardless of
    which named range (or custom dates) produced the window."""
    length = end - start
    return start - length, start
