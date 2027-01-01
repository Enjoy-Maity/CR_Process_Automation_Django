"""Night-SPOC CR board API: planned CRs for the execution date + ITSM status.

Owned by the CR-board builder; see ``features/night_spoc/common.py`` for the
shared date helper.
"""

from __future__ import annotations

import json
import threading

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

import dashboard.views
from dashboard import access
from dashboard.models import MasterCRDatabase
from dashboard.Night_Execution import views as night_views
from dashboard.Night_Execution.services import build_cr_status_payload_from_itsm
from dashboard.views import _timestamp

from .common import resolve_execution_date

DATETIME_FORMAT = "%d-%m-%Y %H:%M:%S"
STATUS_TASK_NAME = "Night-SPOC CR Status Fetch"


def _localise(value):
    if value is None:
        return None
    return timezone.localtime(value).strftime(DATETIME_FORMAT)


@require_GET
@login_required(login_url="login")
@access.module_access_json("night_spoc")
def night_spoc_crs(request):
    """Return all active CRs planned on the execution date across all regions."""
    exec_date, error = resolve_execution_date(request.GET.get("date"))
    if error:
        return JsonResponse({"ok": False, "message": error}, status=400)

    rows = (
        MasterCRDatabase.objects.using("default")
        .filter(execution_date=exec_date, is_active=True)
        .order_by("region", "cr_no")
    )

    crs = [
        {
            "cr_no": row.cr_no,
            "region": row.region,
            "circle": row.circle,
            "priority": row.priority,
            "risk": row.risk,
            "activity_description": row.activity_description,
            "activity_executor": row.activity_executor,
            "planning_status": row.planning_status,
            "scheduled_start_date": _localise(row.scheduled_start_date),
            "scheduled_end_date": _localise(row.scheduled_end_date),
        }
        for row in rows
    ]
    count = len(crs)
    iso_date = exec_date.isoformat()
    return JsonResponse(
        {
            "ok": True,
            "date": iso_date,
            "count": count,
            "crs": crs,
            "message": f"Found {count} CR(s) for {iso_date}",
        }
    )


@require_POST
@login_required(login_url="login")
@access.module_access_json("night_spoc")
def night_spoc_cr_status(request):
    """Start a background ITSM CR status fetch without any region restriction."""
    try:
        body = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "message": "Invalid JSON body"}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({"ok": False, "message": "Invalid JSON body"}, status=400)

    cr_numbers = body.get("cr_numbers")
    if not isinstance(cr_numbers, list) or not cr_numbers:
        return JsonResponse(
            {"ok": False, "message": "cr_numbers must be a non-empty list"},
            status=400,
        )
    if any(not isinstance(cr, str) or not cr.strip() for cr in cr_numbers):
        return JsonResponse(
            {"ok": False, "message": "cr_numbers must be non-empty strings"},
            status=400,
        )
    cr_numbers = [cr.strip() for cr in cr_numbers]

    qs = MasterCRDatabase.objects.using("default").filter(is_active=True)
    raw_date = body.get("date")
    has_date = raw_date is not None and str(raw_date).strip() != ""
    if has_date:
        exec_date, error = resolve_execution_date(raw_date)
        if error:
            return JsonResponse({"ok": False, "message": error}, status=400)
        qs = qs.filter(execution_date=exec_date)

    allowed_crs = set(
        qs.filter(cr_no__in=cr_numbers).values_list("cr_no", flat=True)
    )
    unknown_crs = [cr for cr in cr_numbers if cr not in allowed_crs]
    if unknown_crs:
        scope = " for the given execution date" if has_date else ""
        return JsonResponse(
            {
                "ok": False,
                "message": f"Unknown or inactive CRs{scope}: " + ", ".join(unknown_crs),
            },
            status=400,
        )

    user_email = body.get("user_email") or request.user.email or ""
    job_id = night_views._new_job(request.user.id)
    job = night_views._get_job(job_id)
    task = {"name": STATUS_TASK_NAME}

    def _worker():
        dashboard.views.CURRENT_RUNNING_TASK = task["name"]
        try:
            payload, _logs = build_cr_status_payload_from_itsm(
                cr_numbers=cr_numbers,
                logs=night_views.DualLogList(job["logs"]),
                task=task,
                runtime=job["runtime"],
                headless_arg=False,
                timestamp_fn=_timestamp,
                user_email=user_email,
            )
            job["payload"] = payload
        except Exception as exc:  # keep the job registry consistent on failure
            job["logs"].append(f"{_timestamp()} -- CR status fetch failed: {exc}")
            job["payload"] = {
                "ok": False,
                "statuses": {},
                "message": f"Failed to fetch CR statuses: {exc}",
            }
            job["runtime"]["status"] = "Failed"
        finally:
            job["done"] = True
            if job["runtime"].get("status") != "Failed":
                job["runtime"]["status"] = "Completed"
            dashboard.views.CURRENT_RUNNING_TASK = "No task is running currently."

    threading.Thread(
        target=_worker, name=f"cr-status-{job_id}", daemon=True
    ).start()
    return JsonResponse({"ok": True, "job_id": job_id})
