"""Weekend and holiday helpers shared by Team Management pages and APIs.

Weekends are derived (Saturday/Sunday), holidays come from the
``HolidayCalendar`` table filled by the ``sync_holidays`` command or the
upload on the Team Availability page.
"""

from __future__ import annotations

from datetime import date, timedelta

# datetime.weekday(): Monday=0 ... Saturday=5, Sunday=6.
WEEKEND_DAYS = (5, 6)


def is_weekend(day: date) -> bool:
    return day.weekday() in WEEKEND_DAYS


def month_bounds(first_day: date):
    """Inclusive (start, end) dates of the month containing *first_day*."""
    start = first_day.replace(day=1)
    if start.month == 12:
        next_month = start.replace(year=start.year + 1, month=1)
    else:
        next_month = start.replace(month=start.month + 1)
    return start, next_month - timedelta(days=1)


def month_grid(first_day: date):
    """Six weeks of calendar cells (Monday first) covering the month.

    Each cell is ``{"day": date, "in_month": bool}``.
    """
    start, _end = month_bounds(first_day)
    grid_start = start - timedelta(days=start.weekday())
    return [
        {
            "day": grid_start + timedelta(days=offset),
            "in_month": (grid_start + timedelta(days=offset)).month == start.month,
        }
        for offset in range(42)
    ]


def holiday_map_for_range(office: str, start: date, end: date) -> dict:
    """``{date: holiday name}`` for the range, optionally filtered by office."""
    from dashboard.models import HolidayCalendar

    queryset = HolidayCalendar.objects.using("default").filter(
        date__range=(start, end)
    )
    if office:
        queryset = queryset.filter(office_location__iexact=office)
    return {row.date: row.name for row in queryset}


def non_working_reason(day: date, holiday_map: dict | None = None):
    """'Weekend', the holiday name, or ``None`` for a regular working day."""
    if is_weekend(day):
        return "Weekend"
    if holiday_map:
        return holiday_map.get(day)
    return None
