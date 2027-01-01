"""Team Management views: daily availability entry and availability analysis.

Team members are the existing ``UserManagement`` accounts. Access is limited
to Admin/Validator through the shared navigation registry
(``dashboard.access``).
"""

import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from dashboard import access
from dashboard.models import HolidayCalendar, HolidayMaster, TeamAvailability, UserManagement
from dashboard.utils import holiday_import
from dashboard.utils.holiday_import import import_holiday_data
from dashboard.utils.working_days import (
    holiday_map_for_range,
    holiday_source_map,
    is_weekend,
    month_grid,
    non_working_reason,
)

logger = logging.getLogger(__name__)

# Analysis range key -> exact number of inclusive calendar days in the window.
ANALYSIS_RANGE_DAYS = {
    "day": 1,
    "1m": 30,
    "3m": 90,
    "6m": 180,
    "1y": 365,
}

# Exclusive day categories used by the analysis: a date is a weekend, else a
# holiday from the calendar, else a regular working day.
ANALYSIS_DAY_TYPES = ("working", "holiday", "weekend")

DAY_FORMAT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_FORMAT_RE = re.compile(r"^\d{4}-\d{2}$")
MAX_BIGINT = 9223372036854775807  # 2**63 - 1 (PostgreSQL bigint / Django BigAutoField)
MAX_FUTURE_DAYS = 1
MAX_PAST_DAYS = 5 * 365
MAX_HOLIDAY_UPLOAD_BYTES = 10 * 1024 * 1024

# Fallback office selected on Team Availability when neither an explicit
# ``office=`` query parameter nor the user's office_location is set.
DEFAULT_OFFICE_LOCATION = "India - Noida"

# Editable list of Ericsson office locations ("Country - City") always offered
# in the Team Availability office filter, in addition to offices found in the DB.
OFFICE_LOCATIONS = [
    "India - Gurugram",
    "India - Noida",
    "India - Bengaluru",
    "India - Chennai",
    "India - Kolkata",
    "India - Pune",
    "India - Mumbai",
    "India - Hyderabad",
    "Sweden - Stockholm",
    "Sweden - Gothenburg",
    "Sweden - Linköping",
    "Sweden - Lund",
    "USA - Dallas",
    "USA - San Jose",
    "USA - Bellevue",
    "Canada - Montreal",
    "Canada - Toronto",
    "Mexico - Mexico City",
    "Brazil - São Paulo",
    "UK - Reading",
    "UK - London",
    "Ireland - Dublin",
    "Germany - Düsseldorf",
    "Netherlands - Amstelveen",
    "Belgium - Brussels",
    "France - Paris",
    "Spain - Madrid",
    "Italy - Milan",
    "Italy - Rome",
    "Portugal - Lisbon",
    "Poland - Warsaw",
    "Hungary - Budapest",
    "Czech Republic - Prague",
    "Romania - Bucharest",
    "Greece - Athens",
    "Turkey - Istanbul",
    "Finland - Helsinki",
    "Norway - Oslo",
    "Denmark - Copenhagen",
    "Japan - Tokyo",
    "China - Beijing",
    "China - Shanghai",
    "China - Nanjing",
    "South Korea - Seoul",
    "Taiwan - Taipei",
    "Singapore - Singapore",
    "Malaysia - Kuala Lumpur",
    "Thailand - Bangkok",
    "Philippines - Manila",
    "Indonesia - Jakarta",
    "Vietnam - Hanoi",
    "Australia - Sydney",
    "Australia - Melbourne",
    "New Zealand - Auckland",
    "South Africa - Johannesburg",
    "Kenya - Nairobi",
    "Nigeria - Lagos",
    "Egypt - Cairo",
    "Morocco - Casablanca",
    "UAE - Dubai",
    "Saudi Arabia - Riyadh",
    "Qatar - Doha",
    "Oman - Muscat",
    "Jordan - Amman",
    "Israel - Tel Aviv",
    "Pakistan - Islamabad",
    "Bangladesh - Dhaka",
    "Sri Lanka - Colombo",
    "Nepal - Kathmandu",
    "Argentina - Buenos Aires",
    "Chile - Santiago",
    "Colombia - Bogotá",
    "Peru - Lima",
    "Costa Rica - San José",
]


def _page_context(request, selected_option):
    """Shared shell context for pages extending ``base_module.html``."""
    return {
        "selected_option": selected_option,
        "user_name": request.user.get_full_name() or request.user.username,
        "user_role": access.user_role(request.user),
        "menu_items": access.menu_items_for_user(request.user),
        "menu_sections": access.nav_sections_for_user(request.user),
    }


MIN_CALENDAR_YEAR = 1900
MAX_CALENDAR_YEAR = 2100


def _in_calendar_range(day: date) -> bool:
    """Keep month arithmetic (prev/next) far away from date.min/date.max."""
    return MIN_CALENDAR_YEAR <= day.year <= MAX_CALENDAR_YEAR


def _parse_requested_date(request, default_day):
    raw = (request.GET.get("date") or "").strip()
    if raw and DAY_FORMAT_RE.fullmatch(raw):
        try:
            parsed = date.fromisoformat(raw)
        except ValueError:
            parsed = None
        if parsed and _in_calendar_range(parsed):
            return parsed
    return default_day


def _availability_date_allowed(day, today) -> bool:
    """Past 5 years always; future only 1 day ahead or on weekends/holidays.

    Weekends and imported holidays may be planned ahead until the end of the
    next year (they are the days the team calendar is meant to edit).
    """
    if today - timedelta(days=MAX_PAST_DAYS) <= day <= today + timedelta(
        days=MAX_FUTURE_DAYS
    ):
        return True
    if day > today and day.year <= today.year + 1:
        if is_weekend(day):
            return True
        return (
            HolidayCalendar.objects.using("default").filter(date=day).exists()
            or HolidayMaster.objects.using("default").filter(date=day).exists()
        )
    return False


def _broadcast_availability(day_iso, entries, username, client_nonce=None):
    """Broadcast an availability update to the date's channel group.

    Always invoked after the database transaction has exited/committed so a
    rolled-back write can never be announced and slow channel I/O never holds
    a transaction open. Broadcast failures are logged, never raised.
    """
    broadcast_payload = {
        "date": day_iso,
        "entries": entries,
        "updated_by": username,
        "at": timezone.now().isoformat(),
    }
    if client_nonce:
        broadcast_payload["client_nonce"] = client_nonce
    message = {
        "type": "availability.update",
        "payload": broadcast_payload,
    }
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        async_to_sync(layer.group_send)(
            f"team_availability_{day_iso}", message
        )
    except Exception:
        logger.warning(
            "Failed to broadcast team availability update for %s",
            day_iso,
            exc_info=True,
        )


def _has_valid_requested_date(request) -> bool:
    raw = (request.GET.get("date") or "").strip()
    if not raw or not DAY_FORMAT_RE.fullmatch(raw):
        return False
    try:
        date.fromisoformat(raw)
    except ValueError:
        return False
    return True


@login_required(login_url="login")
@access.module_access("team_availability")
def team_availability_view(request):
    """Month calendar and daily availability editing page (Admin/Validator).

    Also serves ``?format=json&date=YYYY-MM-DD`` as the lightweight per-date
    list endpoint used by the page's polling fallback when WebSockets are not
    available (e.g. under WSGI).
    """
    today = timezone.localdate()
    selected_day = _parse_requested_date(request, today)
    if _has_valid_requested_date(request):
        month_start = selected_day.replace(day=1)
    else:
        month_start = _parse_month(request, today)
        if today.year != month_start.year or today.month != month_start.month:
            selected_day = month_start

    availability = {}
    notes = {}
    rows = TeamAvailability.objects.using("default").filter(date=selected_day)
    for row in rows:
        availability[row.user_id] = row.status
        notes[row.user_id] = row.note

    members = list(
        UserManagement.objects.using("default")
        .filter(is_active=True)
        .order_by("employee_name", "username")
    )

    # The selected day's category is needed by both the JSON polling branch
    # and the rendered page (holiday/weekend rows default to Absent).
    office = _selected_office(request, request.user)
    selected_reason = non_working_reason(
        selected_day,
        holiday_map_for_range(office, selected_day, selected_day),
    )
    if selected_reason == "Weekend":
        selected_day_type = "weekend"
    elif selected_reason:
        selected_day_type = "holiday"
    else:
        selected_day_type = "working"
    # Holidays and weekends default to Absent; only an explicitly saved row
    # overrides that default (and only then is the date counted in analysis).
    default_status = (
        TeamAvailability.STATUS_ABSENT
        if selected_day_type in ("holiday", "weekend")
        else TeamAvailability.STATUS_AVAILABLE
    )

    # Lightweight JSON polling branch: it must return the same defaults as the
    # rendered page, otherwise polling overwrites the Absent holiday default.
    if request.GET.get("format") == "json":
        return JsonResponse(
            {
                "date": selected_day.isoformat(),
                "entries": [
                    {
                        "user_id": member.id,
                        "status": availability.get(member.id, default_status),
                        "note": notes.get(member.id, ""),
                    }
                    for member in members
                ],
            }
        )

    grid = month_grid(month_start)
    grid_start, grid_end = grid[0]["day"], grid[-1]["day"]
    holiday_map = holiday_map_for_range(office, grid_start, grid_end)
    source_map = holiday_source_map(office, grid_start, grid_end)
    for cell in grid:
        cell["reason"] = non_working_reason(cell["day"], holiday_map)
        cell["holiday_source"] = source_map.get(cell["day"], "")
        cell["is_today"] = cell["day"] == today

    member_rows = [
        {
            "member": member,
            "status": availability.get(member.id, default_status),
            "note": notes.get(member.id, ""),
        }
        for member in members
    ]

    weeks = [grid[index:index + 7] for index in range(0, 42, 7)]
    prev_month = month_start - timedelta(days=1)
    next_month = month_start + timedelta(days=32)

    ctx = _page_context(request, "team_availability")
    ctx.update(
        {
            "today": today.isoformat(),
            "selected_date": selected_day.isoformat(),
            "members": members,
            "member_rows": member_rows,
            "status_choices": TeamAvailability.STATUS_CHOICES,
            "availability": availability,
            "month_label": month_start.strftime("%B %Y"),
            "month_value": month_start.strftime("%Y-%m"),
            "prev_month": prev_month.strftime("%Y-%m"),
            "next_month": next_month.strftime("%Y-%m"),
            "weeks": weeks,
            "weekday_labels": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            "selected_reason": selected_reason,
            "selected_day_type": selected_day_type,
            "default_status": default_status,
            "offices": _office_choices(request.user),
            "selected_office": office,
            "holidays_in_view": sorted(holiday_map.items()),
            "holiday_chips": [
                (day, name, source_map.get(day, ""))
                for day, name in sorted(holiday_map.items())
            ],
        }
    )
    return render(request, "dashboard/team_availability.html", ctx)


@login_required(login_url="login")
@access.module_access("team_availability_analysis")
def team_availability_analysis_view(request):
    """Availability trends for the day / 1m / 3m / 6m / 1y (Admin/Validator)."""
    ctx = _page_context(request, "team_availability_analysis")
    ctx["today"] = timezone.localdate().isoformat()
    return render(request, "dashboard/team_availability_analysis.html", ctx)


@login_required(login_url="login")
@access.module_access_json("team_availability")
def team_availability_bulk_update(request):
    """Persist availability for many members at once (POST JSON)."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "Request body must be valid JSON"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "JSON body must be an object"}, status=400)

    raw_date = payload.get("date")
    clean_raw_date = raw_date.strip() if isinstance(raw_date, str) else ""
    if not clean_raw_date or not DAY_FORMAT_RE.fullmatch(clean_raw_date):
        return JsonResponse({"error": "date must be YYYY-MM-DD"}, status=400)
    try:
        day = date.fromisoformat(clean_raw_date)
    except ValueError:
        return JsonResponse({"error": f"Invalid date: {raw_date!r}"}, status=400)

    today = timezone.localdate()
    if not _availability_date_allowed(day, today):
        return JsonResponse(
            {
                "error": (
                    "date is outside the allowed window (past: 5 years; "
                    "future: 1 day, or weekends/holidays up to the end of "
                    "next year)"
                )
            },
            status=400,
        )

    client_nonce = payload.get("client_nonce")
    if client_nonce is not None and (
        not isinstance(client_nonce, str) or len(client_nonce) > 128
    ):
        return JsonResponse(
            {"error": "client_nonce must be a string of at most 128 characters"},
            status=400,
        )

    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        return JsonResponse(
            {"error": "entries must be a non-empty list"}, status=400
        )

    valid_statuses = {value for value, _ in TeamAvailability.STATUS_CHOICES}
    # Deduplicate by user_id (last entry wins) so a single INSERT ... ON CONFLICT
    # statement never touches the same conflict target twice (PostgreSQL).
    by_user = {}
    for item in entries:
        if not isinstance(item, dict):
            return JsonResponse(
                {"error": "Each entry must be a JSON object"}, status=400
            )
        raw_uid = item.get("user_id")
        if isinstance(raw_uid, bool):
            return JsonResponse({"error": f"Invalid user_id: {raw_uid!r}"}, status=400)
        if isinstance(raw_uid, int):
            uid = raw_uid
        elif isinstance(raw_uid, str):
            stripped_uid = raw_uid.strip()
            if not stripped_uid.isdigit() or len(stripped_uid) > 19:
                return JsonResponse({"error": f"Invalid user_id: {raw_uid!r}"}, status=400)
            uid = int(stripped_uid)
        else:
            return JsonResponse({"error": f"Invalid user_id: {raw_uid!r}"}, status=400)

        if uid <= 0 or uid > MAX_BIGINT:
            return JsonResponse({"error": f"Invalid user_id: {raw_uid!r}"}, status=400)

        status = item.get("status")
        if not isinstance(status, str) or status not in valid_statuses:
            return JsonResponse(
                {
                    "error": (
                        f"Invalid status {status!r} for user {uid}; "
                        f"must be one of {sorted(valid_statuses)}"
                    )
                },
                status=400,
            )

        note = item.get("note", "")
        if not isinstance(note, str):
            return JsonResponse(
                {"error": f"Note for user {uid} must be a string"}, status=400
            )
        note = note.strip()
        if len(note) > 255:
            return JsonResponse(
                {"error": f"Note for user {uid} exceeds 255 characters"}, status=400
            )

        by_user[uid] = {"user_id": uid, "status": status, "note": note}

    requested_ids = set(by_user.keys())
    valid_user_ids = set(
        UserManagement.objects.using("default")
        .filter(id__in=requested_ids, is_active=True)
        .values_list("id", flat=True)
    )
    invalid_ids = sorted(requested_ids - valid_user_ids)
    if invalid_ids:
        return JsonResponse(
            {"error": f"Unknown or inactive user_id(s): {invalid_ids}"}, status=400
        )

    now = timezone.now()
    # Deterministic ordering by primary key avoids ON CONFLICT deadlocks when
    # two concurrent submissions update overlapping sets of users.
    ordered_items = sorted(by_user.items(), key=lambda pair: pair[0])
    objs = [
        TeamAvailability(
            user_id=uid,
            date=day,
            status=entry["status"],
            note=entry["note"],
            updated_by=request.user,
            updated_at=now,
        )
        for uid, entry in ordered_items
    ]

    with transaction.atomic(using="default"):
        TeamAvailability.objects.using("default").bulk_create(
            objs,
            update_conflicts=True,
            update_fields=["status", "note", "updated_by", "updated_at"],
            unique_fields=["user", "date"],
        )

    # Outside (after) the atomic block: committed data only, transaction closed.
    clean_entries = [entry for _, entry in ordered_items]
    _broadcast_availability(
        day.isoformat(), clean_entries, request.user.username, client_nonce
    )

    return JsonResponse(
        {
            "date": day.isoformat(),
            "updated": len(objs),
            "statuses": {
                str(uid): entry["status"] for uid, entry in ordered_items
            },
        }
    )


def _validate_analysis_args(range_key, day_type, end_date):
    """Validate and normalise analysis args -> ``(range_key, day_type, date)``.

    ``end_date`` may be ``None``/empty (defaults to today), a ``date`` or an
    ISO ``YYYY-MM-DD`` string. Raises ``ValueError`` on invalid input.
    """
    if range_key not in ANALYSIS_RANGE_DAYS:
        raise ValueError(
            f"Invalid range {range_key!r}; expected one of "
            f"{list(ANALYSIS_RANGE_DAYS)}"
        )
    if day_type not in ANALYSIS_DAY_TYPES:
        raise ValueError(
            f"Invalid day_type {day_type!r}; expected one of "
            f"{list(ANALYSIS_DAY_TYPES)}"
        )
    if end_date is None or end_date == "":
        end = timezone.localdate()
    elif isinstance(end_date, datetime):
        end = end_date.date()
    elif isinstance(end_date, date):
        end = end_date
    else:
        raw_end = str(end_date).strip()
        if not DAY_FORMAT_RE.fullmatch(raw_end):
            raise ValueError("date must be YYYY-MM-DD")
        try:
            end = date.fromisoformat(raw_end)
        except ValueError:
            raise ValueError(f"Invalid date: {raw_end!r}") from None
    if not _in_calendar_range(end):
        raise ValueError("date is outside the supported calendar range")
    return range_key, day_type, end


def parse_analysis_query(params):
    """Validate ``range``, ``day_type`` and ``date`` query params.

    Returns ``(range_key, day_type, end_date)`` with ``end_date`` a ``date``.
    Raises ``ValueError`` (with a user-facing message) on invalid input.
    """
    range_key = params.get("range") or "day"
    day_type = params.get("day_type") or "working"
    raw_end = (params.get("date") or "").strip()
    return _validate_analysis_args(range_key, day_type, raw_end or None)


def build_analysis_payload(range_key, day_type, end_date=None):
    """Aggregated availability payload shared by the analysis API and exports.

    Day categories are exclusive (weekend first, then holiday, else working)
    and ``availability_pct`` uses ``day_counts[day_type]`` as denominator.
    Raises ``ValueError`` on invalid arguments.
    """
    range_key, day_type, end = _validate_analysis_args(
        range_key, day_type, end_date
    )
    start = end - timedelta(days=ANALYSIS_RANGE_DAYS[range_key] - 1)
    status_keys = [value for value, _ in TeamAvailability.STATUS_CHOICES]

    # Exclusive categories for every date in the window. Weekends win over
    # holidays (same precedence as ``non_working_reason``); the remaining dates
    # are regular working days.
    holiday_dates = set(
        HolidayCalendar.objects.using("default")
        .filter(date__range=(start, end))
        .values_list("date", flat=True)
        .distinct()
    ) | set(
        HolidayMaster.objects.using("default")
        .filter(date__range=(start, end))
        .values_list("date", flat=True)
    )
    category_by_date = {}
    day_counts = {key: 0 for key in ANALYSIS_DAY_TYPES}
    current = start
    while current <= end:
        if is_weekend(current):
            category = "weekend"
        elif current in holiday_dates:
            category = "holiday"
        else:
            category = "working"
        category_by_date[current] = category
        day_counts[category] += 1
        current += timedelta(days=1)

    counts_by_user = {}
    holiday_available = {}
    weekend_available = {}
    users_with_rows = set()
    totals = {status: 0 for status in status_keys}
    availability_statuses = {
        TeamAvailability.STATUS_AVAILABLE,
        TeamAvailability.STATUS_BUFFER,
        TeamAvailability.STATUS_TRAINING,
    }

    rows = (
        TeamAvailability.objects.using("default")
        .filter(date__range=(start, end))
        .values("user_id", "status", "date")
    )
    for row in rows:
        uid = row["user_id"]
        users_with_rows.add(uid)
        category = category_by_date.get(row["date"])
        status = row["status"]
        if category is None or status not in totals:
            continue
        if status in availability_statuses:
            if category == "holiday":
                holiday_available[uid] = holiday_available.get(uid, 0) + 1
            elif category == "weekend":
                weekend_available[uid] = weekend_available.get(uid, 0) + 1
        # Holiday/weekend records never leak into working-day numbers, and
        # vice versa: each record belongs to exactly one category.
        if category != day_type:
            continue
        user_counts = counts_by_user.setdefault(uid, {})
        user_counts[status] = user_counts.get(status, 0) + 1
        totals[status] += 1

    users = (
        UserManagement.objects.using("default")
        .filter(Q(is_active=True) | Q(id__in=users_with_rows))
        .order_by("employee_name", "username")
    )

    denominator = day_counts[day_type]

    members = []
    for user in users:
        counts = counts_by_user.get(user.id, {})
        available = counts.get(TeamAvailability.STATUS_AVAILABLE, 0)
        absent = counts.get(TeamAvailability.STATUS_ABSENT, 0)
        buffer = counts.get(TeamAvailability.STATUS_BUFFER, 0)
        training = counts.get(TeamAvailability.STATUS_TRAINING, 0)
        total = available + absent + buffer + training
        total_availability = available + buffer + training
        # Availability % = (Available + Buffer + Training) / days in the
        # selected category * 100.
        availability_pct = (
            round(total_availability * 100.0 / denominator, 2)
            if denominator
            else 0.0
        )
        members.append(
            {
                "user_id": user.id,
                "name": user.employee_name or user.username,
                "role": user.role,
                TeamAvailability.STATUS_AVAILABLE: available,
                TeamAvailability.STATUS_ABSENT: absent,
                TeamAvailability.STATUS_BUFFER: buffer,
                TeamAvailability.STATUS_TRAINING: training,
                "total": total,
                "total_availability": total_availability,
                "holiday_available": holiday_available.get(user.id, 0),
                "weekend_available": weekend_available.get(user.id, 0),
                "availability_pct": availability_pct,
            }
        )

    return {
        "range": range_key,
        "day_type": day_type,
        "day_counts": day_counts,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "totals": totals,
        "members": members,
    }


@login_required(login_url="login")
@access.module_access_json("team_availability_analysis")
def team_availability_analysis_data(request):
    """Aggregated availability data for the analysis page (GET)."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)
    try:
        range_key, day_type, end_date = parse_analysis_query(request.GET)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse(build_analysis_payload(range_key, day_type, end_date))

# -- Month calendar & holiday helpers (shared by Team Availability) ---------

def _parse_month(request, today):
    raw = (request.GET.get("month") or "").strip()
    if MONTH_FORMAT_RE.fullmatch(raw):
        try:
            parsed = date.fromisoformat(raw + "-01")
        except ValueError:
            parsed = None
        if parsed and _in_calendar_range(parsed):
            return parsed
    return today.replace(day=1)


def _office_choices(user):
    offices = set(OFFICE_LOCATIONS)
    offices |= set(
        HolidayCalendar.objects.using("default")
        .values_list("office_location", flat=True)
        .distinct()
    )
    offices |= set(
        UserManagement.objects.using("default")
        .exclude(office_location="")
        .values_list("office_location", flat=True)
        .distinct()
    )
    own_office = (getattr(user, "office_location", "") or "").strip()
    if own_office:
        offices.add(own_office)
    return sorted(office for office in offices if office)


def _selected_office(request, user):
    if "office" in request.GET:
        raw = request.GET["office"].strip()
    else:
        raw = (
            (getattr(user, "office_location", "") or "").strip()
            or DEFAULT_OFFICE_LOCATION
        )
    if not raw:
        return ""
    # Canonicalise casing so the dropdown's <option selected> matches the
    # case-insensitive holiday filter (e.g. "india - gurugram" -> "India - Gurugram").
    for office in _office_choices(user):
        if office.lower() == raw.lower():
            return office
    return raw


@login_required(login_url="login")
@access.module_access("team_availability")
def team_calendar_view(request):
    """Legacy Team Calendar URL: 302 redirect to Team Availability."""
    params = [
        (key, request.GET[key])
        for key in ("month", "date", "office")
        if key in request.GET
    ]
    target = reverse("team_availability")
    if params:
        target = f"{target}?{urlencode(params)}"
    return redirect(target)


@login_required(login_url="login")
@access.module_access_json("team_availability")
def team_holiday_upload(request):
    """Import an uploaded Ericsson holiday calendar (xlsx/csv/pdf) for an office."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    uploaded = request.FILES.get("holiday_file")
    if uploaded is None:
        return JsonResponse({"error": "holiday_file is required"}, status=400)
    if uploaded.size > MAX_HOLIDAY_UPLOAD_BYTES:
        return JsonResponse(
            {"error": "holiday_file is larger than 10 MB"}, status=400
        )
    office = (request.POST.get("office") or "").strip() or (
        getattr(request.user, "office_location", "") or ""
    ).strip()
    if not office:
        return JsonResponse(
            {"error": "office is required (set your office location or pass one)"},
            status=400,
        )
    raw_year = (request.POST.get("year") or "").strip()
    year = int(raw_year) if raw_year.isdigit() else date.today().year
    try:
        summary = import_holiday_data(
            uploaded.read(),
            uploaded.name,
            office=office,
            year=year,
            source=f"upload:{uploaded.name}",
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse(summary)


@login_required(login_url="login")
@access.module_access_json("team_availability")
def team_holiday_sync(request):
    """Download the Ericsson holiday calendar from ERIlink and import it."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    payload = {}
    if request.content_type == "application/json" or (
        not request.POST and request.body
    ):
        try:
            parsed = json.loads(request.body.decode("utf-8")) if request.body else {}
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"error": "Request body must be valid JSON"}, status=400)
        if not isinstance(parsed, dict):
            return JsonResponse({"error": "JSON body must be an object"}, status=400)
        payload = parsed

    raw_office = request.POST.get("office")
    if raw_office is None:
        raw_office = payload.get("office")
    office = str(raw_office or "").strip() or (
        getattr(request.user, "office_location", "") or ""
    ).strip()
    if not office:
        return JsonResponse(
            {"error": "office is required (set your office location or pass one)"},
            status=400,
        )

    raw_year = request.POST.get("year")
    if raw_year is None:
        raw_year = payload.get("year")
    if raw_year is None or (isinstance(raw_year, str) and not raw_year.strip()):
        year = date.today().year
    elif isinstance(raw_year, bool):
        return JsonResponse(
            {"error": "year must be a valid year between 1 and 9999"}, status=400
        )
    elif isinstance(raw_year, int):
        year = raw_year
    elif isinstance(raw_year, str) and raw_year.strip().isdigit():
        year = int(raw_year.strip())
    else:
        return JsonResponse(
            {"error": "year must be a valid year between 1 and 9999"}, status=400
        )
    if not 1 <= year <= 9999:
        return JsonResponse(
            {"error": "year must be a valid year between 1 and 9999"}, status=400
        )

    url = (os.getenv("ERICSSON_HOLIDAY_URL", "") or "").strip()
    cookie = os.getenv("ERLINK_COOKIE", "") or ""
    cookie_file = os.getenv("ERLINK_COOKIE_FILE", "") or ""
    if not cookie and cookie_file and os.path.isfile(cookie_file):
        cookie = holiday_import.cookie_header_from_file(cookie_file)
    if not url or not cookie:
        return JsonResponse(
            {
                "error": (
                    "ERIlink download is not configured on the server. Set "
                    "ERICSSON_HOLIDAY_URL and ERLINK_COOKIE (or "
                    "ERLINK_COOKIE_FILE) environment variables."
                )
            },
            status=400,
        )

    try:
        data, filename = holiday_import.download_holiday_calendar(
            url, cookie=cookie
        )
        summary = holiday_import.import_holiday_data(
            data, filename, office=office, year=year, source=url
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse(summary)
