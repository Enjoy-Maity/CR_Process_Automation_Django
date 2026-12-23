"""Team Management views: daily availability entry and availability analysis.

Team members are the existing ``UserManagement`` accounts. Access is limited
to Admin/Validator through the shared navigation registry
(``dashboard.access``).
"""

import json
import logging
import re
from datetime import date, timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone

from dashboard import access
from dashboard.models import TeamAvailability, UserManagement

logger = logging.getLogger(__name__)

# Analysis range key -> exact number of inclusive calendar days in the window.
ANALYSIS_RANGE_DAYS = {
    "day": 1,
    "1m": 30,
    "3m": 90,
    "6m": 180,
    "1y": 365,
}

DAY_FORMAT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_BIGINT = 9223372036854775807  # 2**63 - 1 (PostgreSQL bigint / Django BigAutoField)
MAX_FUTURE_DAYS = 1
MAX_PAST_DAYS = 5 * 365


def _page_context(request, selected_option):
    """Shared shell context for pages extending ``base_module.html``."""
    return {
        "selected_option": selected_option,
        "user_name": request.user.get_full_name() or request.user.username,
        "user_role": access.user_role(request.user),
        "menu_items": access.menu_items_for_user(request.user),
        "menu_sections": access.nav_sections_for_user(request.user),
    }


def _parse_requested_date(request, default_day):
    raw = (request.GET.get("date") or "").strip()
    if raw and DAY_FORMAT_RE.fullmatch(raw):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return default_day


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


@login_required(login_url="login")
@access.module_access("team_availability")
def team_availability_view(request):
    """Daily availability entry page (Admin/Validator).

    Also serves ``?format=json&date=YYYY-MM-DD`` as the lightweight per-date
    list endpoint used by the page's polling fallback when WebSockets are not
    available (e.g. under WSGI).
    """
    today = timezone.localdate()
    selected_day = _parse_requested_date(request, today)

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

    if request.GET.get("format") == "json":
        return JsonResponse(
            {
                "date": selected_day.isoformat(),
                "entries": [
                    {
                        "user_id": member.id,
                        "status": availability.get(
                            member.id, TeamAvailability.STATUS_AVAILABLE
                        ),
                        "note": notes.get(member.id, ""),
                    }
                    for member in members
                ],
            }
        )

    member_rows = [
        {
            "member": member,
            "status": availability.get(
                member.id, TeamAvailability.STATUS_AVAILABLE
            ),
            "note": notes.get(member.id, ""),
        }
        for member in members
    ]

    ctx = _page_context(request, "team_availability")
    ctx.update(
        {
            "today": today.isoformat(),
            "selected_date": selected_day.isoformat(),
            "members": members,
            "member_rows": member_rows,
            "status_choices": TeamAvailability.STATUS_CHOICES,
            "availability": availability,
        }
    )
    return render(request, "dashboard/team_availability.html", ctx)


@login_required(login_url="login")
@access.module_access("team_availability_analysis")
def team_availability_analysis_view(request):
    """Availability trends for the day / 1m / 3m / 6m / 1y (Admin/Validator)."""
    ctx = _page_context(request, "team_availability_analysis")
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
    if day > today + timedelta(days=MAX_FUTURE_DAYS) or day < today - timedelta(
        days=MAX_PAST_DAYS
    ):
        return JsonResponse(
            {
                "error": (
                    "date is outside the allowed window (at most 1 day in the "
                    "future or 5 years in the past)"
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


@login_required(login_url="login")
@access.module_access_json("team_availability_analysis")
def team_availability_analysis_data(request):
    """Aggregated availability data for the analysis page (GET)."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    range_key = request.GET.get("range") or "day"
    if range_key not in ANALYSIS_RANGE_DAYS:
        return JsonResponse(
            {
                "error": (
                    f"Invalid range {range_key!r}; expected one of "
                    f"{list(ANALYSIS_RANGE_DAYS)}"
                )
            },
            status=400,
        )

    today = timezone.localdate()
    end = today
    start = today - timedelta(days=ANALYSIS_RANGE_DAYS[range_key] - 1)
    status_keys = [value for value, _ in TeamAvailability.STATUS_CHOICES]

    counts_by_user = {}
    users_with_rows = set()
    totals = {status: 0 for status in status_keys}

    rows = (
        TeamAvailability.objects.using("default")
        .filter(date__range=(start, end))
        .values("user_id", "status")
        .annotate(count=Count("id"))
    )
    for row in rows:
        uid = row["user_id"]
        status = row["status"]
        count = row["count"]
        users_with_rows.add(uid)
        if status not in totals:
            continue
        user_counts = counts_by_user.setdefault(uid, {})
        user_counts[status] = user_counts.get(status, 0) + count
        totals[status] += count

    users = (
        UserManagement.objects.using("default")
        .filter(Q(is_active=True) | Q(id__in=users_with_rows))
        .order_by("employee_name", "username")
    )

    members = []
    for user in users:
        counts = counts_by_user.get(user.id, {})
        available = counts.get(TeamAvailability.STATUS_AVAILABLE, 0)
        absent = counts.get(TeamAvailability.STATUS_ABSENT, 0)
        buffer = counts.get(TeamAvailability.STATUS_BUFFER, 0)
        training = counts.get(TeamAvailability.STATUS_TRAINING, 0)
        total = available + absent + buffer + training
        availability_pct = (
            round(available * 100.0 / total, 2) if total > 0 else 0.0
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
                "availability_pct": availability_pct,
            }
        )

    return JsonResponse(
        {
            "range": range_key,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "totals": totals,
            "members": members,
        }
    )
