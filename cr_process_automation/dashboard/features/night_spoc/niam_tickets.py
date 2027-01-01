"""Night-SPOC NIAM ticket API (read-only list for the execution date).

Owned by the NIAM-tickets builder; see ``features/night_spoc/common.py`` for the
shared date helper.
"""

from __future__ import annotations

from collections import Counter

from django.contrib.auth.decorators import login_required
from django.db.models import F
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from dashboard import access
from dashboard.models import NIAMTicketGenerationTable
from dashboard.features.night_spoc.common import resolve_execution_date

TICKET_FIELDS = (
    "id",
    "sr_or_change_number",
    "activity_title",
    "node_details",
    "requested_for_email",
    "domain",
    "access_type",
    "niam_ticket_status",
    "failure_reason",
    "project_name",
    "request_for",
)


def _normalise_status(value) -> str:
    """Normalise a stored status for summary counts (blank/None -> Pending)."""
    return str(value or "").strip() or "Pending"


@require_GET
@login_required(login_url="login")
@access.module_access_json("night_spoc")
def night_spoc_niam_tickets(request):
    """Return NIAM ticket rows and per-status counts for an execution date.

    Route: GET ``/api/night-spoc/niam-tickets/`` (name ``night_spoc_niam_tickets``).
    Query params: optional ``date=YYYY-MM-DD`` (defaults to T+1 via
    ``resolve_execution_date``). Invalid ``date`` returns HTTP 400
    ``{"ok": False, "message": ...}``.

    Auth: ``@require_GET``, ``@login_required`` and
    ``@access.module_access_json("night_spoc")`` (Night-SPOC or Admin -> 200,
    Executor -> 403, anonymous -> 302 redirect to login).

    Returns:
        JsonResponse: HTTP 200 ``{"ok": True, "date": iso, "count": n,
        "summary": {...status counts..., "total": n}, "tickets": [...],
        "message": "..."}``. Ordered by ``sr_or_change_number`` then ``sno``
        (nulls last). Strictly read-only.
    """
    execution_date, error = resolve_execution_date(request.GET.get("date"))
    if error or execution_date is None:
        return JsonResponse(
            {"ok": False, "message": error or "Invalid execution date."},
            status=400,
        )

    tickets = list(
        NIAMTicketGenerationTable.objects.using("default")
        .filter(execution_date=execution_date)
        .order_by(
            F("sr_or_change_number").asc(nulls_last=True),
            F("sno").asc(nulls_last=True),
            "id",
        )
        .values(*TICKET_FIELDS)
    )

    counts = Counter(_normalise_status(row["niam_ticket_status"]) for row in tickets)
    summary = {status: counts[status] for status in sorted(counts)}
    summary["total"] = len(tickets)

    date_iso = execution_date.isoformat()
    if tickets:
        message = f"{len(tickets)} NIAM ticket row(s) found for {date_iso}."
    else:
        message = f"No NIAM tickets found for {date_iso}."

    return JsonResponse(
        {
            "ok": True,
            "date": date_iso,
            "count": len(tickets),
            "summary": summary,
            "tickets": tickets,
            "message": message,
        }
    )
