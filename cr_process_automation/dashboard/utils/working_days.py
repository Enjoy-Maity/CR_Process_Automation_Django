"""Weekend and holiday helpers shared by Team Management pages and APIs.

Weekends are derived (Saturday/Sunday), holidays come from the
``HolidayCalendar`` table filled by the ``sync_holidays`` command or the
upload on the Team Availability page.

Imported by ``dashboard.Team.views`` (Team Availability grid and analysis)
and exercised by ``Tests.dashboard.test_holidays``.
"""

from __future__ import annotations

from datetime import date, timedelta

# datetime.weekday(): Monday=0 ... Saturday=5, Sunday=6.
WEEKEND_DAYS = (5, 6)


def is_weekend(day: date) -> bool:
    """Return True when *day* is a Saturday or Sunday."""
    return day.weekday() in WEEKEND_DAYS


def month_bounds(first_day: date):
    """Return inclusive ``(start, end)`` dates of the month containing *first_day*.

    Args:
        first_day: Any ``date`` within the target month; its day component is
            ignored.

    Returns:
        Tuple ``(first_of_month, last_of_month)``.
    """
    start = first_day.replace(day=1)
    if start.month == 12:
        next_month = start.replace(year=start.year + 1, month=1)
    else:
        next_month = start.replace(month=start.month + 1)
    return start, next_month - timedelta(days=1)


def month_grid(first_day: date):
    """Return six weeks of calendar cells (Monday first) covering the month.

    Each cell is ``{"day": date, "in_month": bool}``. The grid always has 42
    cells starting on the Monday on or before the 1st of the month, so
    leading/trailing days from adjacent months are included with
    ``in_month=False``.

    Args:
        first_day: Any ``date`` within the target month.

    Returns:
        List of 42 cell dictionaries in chronological order.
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


def _office_calendar_q(office):
    """Q matching every office name that shares *office*'s holiday calendar."""
    from django.db.models import Q

    from dashboard.utils.office_mapping import office_calendar_names

    query = Q()
    for name in office_calendar_names(office):
        query |= Q(office_location__iexact=name)
    return query


def _office_has_calendar(office: str) -> bool:
    """True when *office* (or a peer sharing its column) has holiday rows."""
    from dashboard.models import HolidayCalendar

    return (
        HolidayCalendar.objects.using("default")
        .filter(_office_calendar_q(office))
        .exists()
    )


def holiday_map_for_range(office: str, start: date, end: date) -> dict:
    """Return ``{date: holiday name}`` for an inclusive range, optionally by office.

    For a specific *office* only that office's ``HolidayCalendar`` rows are
    returned - another office's holidays are never shown. The shared
    ``HolidayMaster`` calendar is used only when the office has no calendar at
    all (fallback). With no office, every office row and the global calendar
    are merged (office-specific names win for the same date). ``office`` is
    matched case-insensitively when non-empty.

    Args:
        office: Office location filter, or ``""``/``None`` for all offices.
        start: Inclusive range start date.
        end: Inclusive range end date.

    Returns:
        Dict mapping each matching ``date`` to its holiday name.
    """
    from dashboard.models import HolidayCalendar, HolidayMaster

    global_rows = {
        row.date: row.name
        for row in HolidayMaster.objects.using("default").filter(
            date__range=(start, end)
        )
    }
    queryset = HolidayCalendar.objects.using("default").filter(
        date__range=(start, end)
    )

    if office:
        if not _office_has_calendar(office):
            return dict(global_rows)
        return {
            row.date: row.name
            for row in queryset.filter(_office_calendar_q(office))
        }

    mapping = dict(global_rows)
    for row in queryset:
        mapping[row.date] = row.name
    return mapping


def holiday_source_map(office: str, start: date, end: date) -> dict[date, str]:
    """Return ``{date: "office" | "global"}`` for an inclusive range.

    Follows the same policy as :func:`holiday_map_for_range`: a date maps to
    ``"office"`` when a ``HolidayCalendar`` row matches *office*
    (case-insensitively; any office when *office* is empty/falsy). The shared
    ``HolidayMaster`` calendar is reported as ``"global"`` only when the
    selected office has no calendar at all (fallback), or for dates with no
    office row when no office is selected. Keys match
    :func:`holiday_map_for_range` for the same inputs.

    Args:
        office: Office location filter, or ``""``/``None`` for all offices.
        start: Inclusive range start date.
        end: Inclusive range end date.

    Returns:
        Dict mapping each matching ``date`` to ``"office"`` or ``"global"``.
    """
    from dashboard.models import HolidayCalendar, HolidayMaster

    global_dates = set(
        HolidayMaster.objects.using("default")
        .filter(date__range=(start, end))
        .values_list("date", flat=True)
    )
    office_queryset = HolidayCalendar.objects.using("default").filter(
        date__range=(start, end)
    )
    if office:
        office_queryset = office_queryset.filter(_office_calendar_q(office))
    office_dates = set(office_queryset.values_list("date", flat=True))

    if office:
        if not _office_has_calendar(office):
            return {day: "global" for day in global_dates}
        return {day: "office" for day in office_dates}

    sources = {day: "global" for day in global_dates}
    sources.update({day: "office" for day in office_dates})
    return sources


def non_working_reason(day: date, holiday_map: dict | None = None):
    """Return ``'Weekend'``, the holiday name, or ``None`` for a working day.

    Weekends take precedence over holidays: a holiday falling on a Saturday or
    Sunday returns ``"Weekend"``. Falsy ``holiday_map`` values (``None`` or
    ``{}``) skip the holiday lookup entirely.

    Args:
        day: Date to classify.
        holiday_map: Optional ``{date: name}`` mapping as built by
            :func:`holiday_map_for_range`.

    Returns:
        ``"Weekend"``, a holiday name string, or ``None``.
    """
    if is_weekend(day):
        return "Weekend"
    if holiday_map:
        return holiday_map.get(day)
    return None
