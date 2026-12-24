from pathlib import Path
from collections import deque
from urllib.parse import urlencode
from dateutil import parser
from datetime import datetime, timedelta
import json
import shutil
import sqlite3
import sys
import re
import traceback
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
import pandas as pd
from django.db import connection, connections, transaction, IntegrityError
from django.db.models import Count, Max, Q
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, FileResponse, Http404
from django.shortcuts import render, redirect
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.core.serializers.json import DjangoJSONEncoder
from .forms import LoginForm, TwoFactorAuthForm, PasswordAuthForm, NiamCredentialsForm, ChangePasswordForm
from . import access
from dashboard.access import module_access, module_access_json
# from django.contrib.auth import get_user_model
from .models import (
    MasterCRDatabase,
    SelectedDateTable,
    UserManagement,
    RegionLock,
    TaskRun,
    TaskLog,
    AutomationTask,
    CRWiseStatus,
)
from .utils import task_runtime
from .utils.task_runtime import RUN_REGISTRY
from .utils.niam_paths import niam_output_path_for, niam_template_path_for
from .utils import region_paths
from .utils import region_status
from .utils import consolidated_downloads
from .utils.region_paths import primary_region
from .utils.selected_regions import (
    get_selected_regions,
    set_selected_regions,
    effective_regions,
    region_is_selected,
)
from .utils.niam_region import region_for_niam_row
from .exceptions import (
    ValidationException,
    NotFoundException,
    TaskExecutionException,
    AuthenticationException,
    DatabaseException
)
from .utils.exception_handler import handle_exceptions
from dashboard.services import (
    update_cr_flag_atomic,
    get_crs_by_region,
    get_cr_count_by_region,
    validate_cr_exists
)
import uuid
import logging

logger = logging.getLogger(__name__)

TASKS = [
    {"id": 1, "sequence_no": 1, "name": "RAW Report to Template", "download_required": True},
    {"id": 2, "sequence_no": 2, "name": "CR Hygiene Checks (Non-BPMS)", "download_required": True},
    {"id": 3, "sequence_no": 3, "name": "Install/Test Plan Downloads", "download_required": True},
    {"id": 4, "sequence_no": 4, "name": "CR Hygiene Checks (BPMS)", "download_required": True},
    {"id": 5, "sequence_no": 5, "name": "MOP Attachment & Approvals", "download_required": True},
    {"id": 6, "sequence_no": 6, "name": "Final Email Package", "download_required": True},
]

# NIAM Ticket Generation is triggered from the NIAM Template Database page, not
# the CR Planning task table, so it is kept out of TASKS but startable.
NIAM_TASK_ID = 7
NIAM_TASK = {
    "id": NIAM_TASK_ID,
    "sequence_no": NIAM_TASK_ID,
    "name": "NIAM Ticket Generation",
    "download_required": True,
}

# "Fetch CRs" is triggered from the NIAM Template Database "Fetch CR" button.
# It validates that the selected date has CR data (MasterCRDatabase /
# SelectedDateTable) and then (re)builds that date's SelectedDateTable rows
# from MasterCRDatabase. Kept out of TASKS so it does not appear as a row on
# the CR Planning page — it only runs from the NIAM page.
FETCH_CRS_TASK_ID = 8
FETCH_CRS_TASK = {
    "id": FETCH_CRS_TASK_ID,
    "sequence_no": FETCH_CRS_TASK_ID,
    "name": "Fetch CRs",
    "download_required": False,
}

# "Raise NIAM Tickets" is triggered from the NIAM Template Database page's
# "NIAM Ticket Generator" button. It raises the real NIAM tickets (Playwright)
# for the rows shown on that page and writes an RITM Output workbook.
# Kept out of TASKS for the same reason as the two NIAM tasks above.
RAISE_NIAM_TICKET_TASK_ID = 9
RAISE_NIAM_TICKET_TASK = {
    "id": RAISE_NIAM_TICKET_TASK_ID,
    "sequence_no": RAISE_NIAM_TICKET_TASK_ID,
    "name": "Raise NIAM Tickets",
    "download_required": True,
}

ALL_TASKS = TASKS + [NIAM_TASK, FETCH_CRS_TASK, RAISE_NIAM_TICKET_TASK]

# Region locks are held for this long without a heartbeat, then become free.
REGION_LOCK_TTL_SECONDS = 120
REGION_KEYS = ("north", "west", "east", "south")

TASKS_REQUIRING_AUTH = {1, 2, 3, 4, 5}

# A second start for the same (user, task) would replace the runtime that the
# first Playwright thread is still waiting on, so refuse it explicitly.
ACTIVE_RUN_STATUSES = {
    "Running",
    "Waiting for Password",
    "Waiting for OTP",
    "Waiting for Sign-in Approval",
}


def _requires_auth(task_id):
    """Check if a task requires authentication."""
    return task_id in TASKS_REQUIRING_AUTH

TASK_RUNTIME = {
    task["id"]: {
        "status": "Pending",
        "download_ready": False,
        "download_name": "",
        "total_crs": 0,
        "north_crs": 0,
        "west_crs": 0,
        "east_crs": 0,
        "south_crs": 0,
        "logs": [f"{task['name']} is waiting for execution."],
        "requires_auth": _requires_auth(task["id"]),
        "otp_required": False,
        "otp": None,
        "otp_event": threading.Event(),
        "password_required": False,
        "password": None,
        "pwd_event": threading.Event(),
        "notice_required": False,
        "notice_text": "",
        "alert_required": False,
        "alert_title": "",
        "alert_text": "",
        "alert_seq": 0,
    }
    for task in ALL_TASKS
}

GLOBAL_LOGS = ["Dashboard loaded successfully.", "Waiting for task execution."]
CURRENT_RUNNING_TASK = "No task is running currently."

REGION_DATABASES = {
    "north_crs": "North.db",
    "west_crs": "West.db",
    "east_crs": "East.db",
    "south_crs": "South.db",
}

TASK_MODULE_MAP = {
    1: "dashboard.task_modules.raw_report_to_template.tasks",
    2: "dashboard.task_modules.cr_hygiene_checks.tasks",
    3: "dashboard.task_modules.install_test_plan_downloads.tasks",
    4: "dashboard.task_modules.bpms_cr_hygiene_checks.tasks",
    5: "dashboard.task_modules.mop_attachment_approvals.tasks",
    6: "dashboard.task_modules.final_email_package.tasks",
    7: "dashboard.task_modules.niam_ticket_generation.tasks",
    8: "dashboard.task_modules.niam_ticket_generation.tasks",
    9: "dashboard.task_modules.niam_ticket_generation.niam_ticket_generation_tasks",
}


@require_http_methods(["GET", "HEAD"])
def health_check(request):
    """
    Liveness/readiness probe (used by monitoring / load balancers).

    Intentionally unauthenticated and cheap: it only checks that the
    application and the default database are reachable.
    """
    db_ok = True
    try:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        logger.exception("Health check: database is unreachable.")
        db_ok = False

    return JsonResponse(
        {"status": "ok" if db_ok else "degraded", "database": db_ok},
        status=200 if db_ok else 503,
    )


_LOGIN_REASON_MESSAGES = {
    "other-device": (
        "You were signed out because your account signed in on another device."
    ),
}


def _login_reason_message(request):
    """Human message for a redirect that carried ?reason=... back to login."""
    reason = (request.GET.get("reason") or "").strip().lower()
    return _LOGIN_REASON_MESSAGES.get(reason, "")


def login_view(request):
    """Handle user login."""
    if request.user.is_authenticated:
        return redirect("home")
    message = _login_reason_message(request)
    if request.method == "POST":
        form = LoginForm(request.POST)
        if form.is_valid():
            username = form.cleaned_data["username"]
            password = form.cleaned_data["password"]
            user = authenticate(request, username=username, password=password)
            if user is not None:
                login(request, user)
                logger.info(f"User {username} logged in successfully")
                return redirect("home")
            message = "Invalid username or password"
            logger.warning(f"Failed login attempt for user {username}")
    else:
        form = LoginForm()
    return render(request, "dashboard/login.html", {"form": form, "message": message})


def logout_view(request):
    """Handle user logout and release any region locks they hold."""
    user = request.user.username if request.user.is_authenticated else "Unknown"
    if request.user.is_authenticated:
        RUN_REGISTRY.clear_all_for_user(request.user.id)
        try:
            RegionLock.objects.using("default").filter(locked_by=request.user).delete()
        except Exception:
            logger.exception("Failed to release region locks on logout for %s", user)
    logout(request)
    logger.info(f"User {user} logged out")
    return redirect("login")


def _task_by_id(task_id):
    """Get task by ID (includes the NIAM generator task)."""
    try:
        return next((task for task in ALL_TASKS if task["id"] == task_id), None)
    except Exception as e:
        logger.error(f"Error retrieving task {task_id}: {str(e)}")
        return None


def _downloads_root():
    """Get or create downloads directory."""
    root = Path(settings.MEDIA_ROOT) / "task_downloads"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _database_root():
    """Get or create database directory."""
    root = Path(settings.MEDIA_ROOT) / "generated_databases" / datetime.now().strftime("%Y-%m-%d")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _timestamp():
    """Current local timestamp for log lines (never UTC)."""
    return timezone.localtime().strftime("%Y-%m-%d %H:%M:%S")


def _local_time(value, fmt="%Y-%m-%d %H:%M:%S"):
    """Format a stored datetime in the app's local time zone, not UTC.

    Database datetimes are timezone-aware (``USE_TZ = True``) and stored in
    UTC, so every user-facing time must go through ``localtime`` first.
    Naive datetimes (already local) and plain dates are formatted unchanged.
    """
    if not value:
        return ""
    try:
        if timezone.is_aware(value):
            value = timezone.localtime(value)
    except (ValueError, TypeError, OverflowError):
        pass
    try:
        return value.strftime(fmt)
    except (AttributeError, ValueError):
        return str(value)


# Playwright's sync API runs an asyncio loop in the worker thread. Django
# blocks ORM access while such a loop is active, so DB writes triggered from
# task logs must happen on a separate, loop-free thread.
_TASK_DB_WRITERS = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="task-db-writer",
)


def _write_on_db_thread(write):
    """Run a sync DB write outside any asyncio loop active in this thread."""
    return _TASK_DB_WRITERS.submit(write).result(timeout=15)


def _persist_user_log(runtime, message):
    """Persist one log line against the owning user's TaskRun."""
    run_id = runtime.get("task_run_id")
    username = runtime.get("username")
    if username:
        _write_user_log_file(username, message)
    if not run_id:
        return
    try:
        _write_on_db_thread(
            lambda: TaskLog.objects.using("default").create(
                run_id=run_id,
                level="INFO",
                message=str(message),
            )
        )
    except Exception:
        logger.exception("Failed to persist user task log for run %s", run_id)


# One log file per user under LOGS_DIR/user_logs/<username>.log; every line
# carries the timestamp and the username so simultaneous users can be told
# apart in the file.
_USER_LOG_FILE_LOCK = threading.Lock()


def _write_user_log_file(username, message):
    try:
        safe_name = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(username).strip()).strip("_.")
        if not safe_name:
            return
        log_path = Path(settings.LOGS_DIR) / "user_logs" / f"{safe_name}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        line = f"{_timestamp()} [{username}] {message}\n"
        with _USER_LOG_FILE_LOCK:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(line)
    except Exception:
        # Log-file failures must never break the task itself.
        logger.exception("Failed to write user log file for %s", username)


class UserLogList(list):
    """
    Live log buffer for one run. Every append (including appends made inside
    task modules, which receive this object as their ``GLOBAL_LOGS`` argument)
    is persisted against the authenticated user's TaskRun.
    """

    def __init__(self, runtime, initial=()):
        super().__init__(initial)
        self._runtime = runtime

    def append(self, item):
        super().append(item)
        _persist_user_log(self._runtime, item)

    def extend(self, items):
        for item in items:
            self.append(item)

    def __iadd__(self, other):
        self.extend(other)
        return self

    def __add__(self, other):
        result = UserLogList(self._runtime, list(self))
        result.extend(other)
        return result


def log_user(runtime, message):
    """
    Append a message to the requesting user's live log buffer. It is persisted
    automatically by UserLogList; nothing touches the process-wide GLOBAL_LOGS,
    so one user's messages can never surface in another user's session.
    """
    logs = runtime.get("logs")
    if not isinstance(logs, UserLogList):
        # Older/iframe callers may still hold a plain list; wrap it so future
        # appends persist too, and persist the existing messages once.
        logs = UserLogList(runtime, logs or [])
        runtime["logs"] = logs
        for existing in list(logs):
            _persist_user_log(runtime, existing)
    logs.append(message)


def _count_rows_in_sqlite(db_path):
    """Count rows in SQLite database."""
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        tables = cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        if not tables:
            return 0
        table_name = tables[0][0]
        row = cur.execute(f'SELECT COUNT(*) FROM "{table_name}"').fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _load_regional_counts():
    """Load CR counts by region."""
    counts = {"north_crs": 0, "west_crs": 0, "east_crs": 0, "south_crs": 0}
    db_root = _database_root()
    for field_name, file_name in REGION_DATABASES.items():
        counts[field_name] = _count_rows_in_sqlite(db_root / file_name)
    counts["total_crs"] = sum([counts["north_crs"], counts["west_crs"], counts["east_crs"], counts["south_crs"]])
    return counts


def _apply_counts_to_tasks():
    """Apply counts to task runtime."""
    counts = _load_regional_counts()
    for task in TASKS:
        runtime = TASK_RUNTIME[task["id"]]
        runtime.update(counts)


def _merge_runtime_for_request(user_id, task_id):
    """
    Build the UI state for one task from static defaults plus the requesting
    user's current run context.

    ``TASK_RUNTIME`` is only a source of regional counts/default labels now;
    auth flags, events and status come exclusively from ``RUN_REGISTRY`` so a
    stale global runtime can never open an iframe for the wrong run/user.
    """
    defaults = TASK_RUNTIME[task_id]
    merged = {
        "status": "Pending",
        "download_ready": False,
        "download_name": "",
        "download_url": "",
        "logs": [f"{defaults.get('name', f'Task {task_id}')} is waiting for execution."],
        "requires_auth": defaults.get("requires_auth", False),
        "otp_required": False,
        "password_required": False,
        "notice_required": False,
        "notice_text": "",
        "alert_required": False,
        "alert_title": "",
        "alert_text": "",
        "alert_seq": 0,
        "run_key": "",
        "total_crs": defaults.get("total_crs", 0),
        "north_crs": defaults.get("north_crs", 0),
        "west_crs": defaults.get("west_crs", 0),
        "east_crs": defaults.get("east_crs", 0),
        "south_crs": defaults.get("south_crs", 0),
        # True while this user's own run for the task is still live; the Start
        # button stays disabled across navigation until it ends.
        "is_active": False,
    }
    ctx = RUN_REGISTRY.peek(user_id, task_id) if user_id is not None else None
    merged["is_active"] = bool(
        ctx and ctx.get("status") in ACTIVE_RUN_STATUSES
    )
    if ctx:
        merged.update({
            "status": ctx.get("status", merged["status"]),
            "download_ready": ctx.get("download_ready", False),
            "download_name": ctx.get("download_name", ""),
            "download_url": ctx.get("download_url", ""),
            "otp_required": bool(ctx.get("otp_required", False)),
            "password_required": bool(ctx.get("password_required", False)),
            "notice_required": bool(ctx.get("notice_required", False)),
            "notice_text": ctx.get("notice_text", "") or "",
            "alert_required": bool(ctx.get("alert_required", False)),
            "alert_title": ctx.get("alert_title", "") or "",
            "alert_text": ctx.get("alert_text", "") or "",
            "alert_seq": int(ctx.get("alert_seq", 0) or 0),
            "logs": ctx.get("logs", merged["logs"]),
            "run_key": ctx.get("run_key", "") or "",
        })
    return merged


def _build_tasks_for_ui(user_id=None, include_niam=False):
    """Build task data for UI, scoped to the requesting user when given."""
    task_defs = list(TASKS)
    if include_niam:
        task_defs += [NIAM_TASK, FETCH_CRS_TASK, RAISE_NIAM_TICKET_TASK]
    return [
        {**task, **_merge_runtime_for_request(user_id, task["id"])}
        for task in task_defs
    ]


def _user_logs(request, limit=20):
    """
    Return only the requesting user's logs for the current login session.

    TaskRun/triggered_by + session_key are the source of truth, so the result
    cannot leak across users even if the process restarts or is restarted with
    more than one worker.  Every line is prefixed with the owning username so
    the panel is explicit about whose log a line is.
    """
    if not request.user.is_authenticated:
        return []

    username = request.user.username
    qs = (
        TaskLog.objects.using("default")
        .filter(
            run__triggered_by=request.user,
            run__session_key=request.session.session_key or "",
        )
        .order_by("-created_at")[:limit]
    )
    return [
        f"[{username}] {entry.message} ---- {_local_time(entry.created_at)}"
        for entry in reversed(list(qs))
    ]


def _split_log(entry):
    """Split log entry into message and timestamp."""
    if "----" in entry:
        message, ts = entry.rsplit("----", 1)
        return {"message": message.strip(), "timestamp": ts.strip()}
    return {"message": entry, "timestamp": ""}


def _common_context(request):
    """Build common context for templates."""
    if request.user.is_authenticated:
        user_name = request.user.get_full_name() or request.user.username
        user_role = getattr(request.user, 'role', 'User')
        user_id = request.user.id
        running_tasks = _running_tasks_for(user_id)
        task_logs = _user_logs(request)
    else:
        user_name = "Guest"
        user_role = "Standard User"
        user_id = None
        running_tasks = []
        task_logs = []

    return {
        "page_title": "CR Process Automation",
        "selected_option": "cr_planning",
        "user_name": user_name,
        "user_role": user_role,
        "running_tasks": running_tasks,
        "task_logs": [_split_log(x) for x in task_logs],
        "tasks": _build_tasks_for_ui(user_id),
        "menu_items": access.menu_items_for_user(request.user),
        "menu_sections": access.nav_sections_for_user(request.user),
    }


def _running_tasks_for(user_id):
    """Active runs for one user, oldest first (stack order for the footer)."""
    items = []
    for task_id, ctx in RUN_REGISTRY.all_for_user(user_id).items():
        if ctx.get("status") not in ACTIVE_RUN_STATUSES:
            continue
        task = _task_by_id(task_id)
        items.append({
            "task_id": task_id,
            "name": task["name"] if task else f"Task {task_id}",
            "status": ctx.get("status", "Running"),
            "started_at": ctx.get("started_at") or 0,
        })
    items.sort(key=lambda item: (item["started_at"], item["task_id"]))
    return items


@login_required(login_url="login")
def home_view(request):
    """Intermediary home page: role-based access to the app modules."""
    ctx = _common_context(request)
    ctx["selected_option"] = "home"
    ctx["modules"] = access.modules_for_user(request.user)
    ctx["nav_sections"] = access.nav_sections_for_user(request.user)
    return render(request, "dashboard/home_landing.html", ctx)


@login_required(login_url="login")
@module_access("cr_planning")
def cr_planning_view(request):
    """Render CR planning page."""
    return render(request, "dashboard/home.html", _common_context(request))


# People shown on the Contact Us page. Only email is published today; add a
# "phone" value here when a real number should be displayed.
CONTACT_PEOPLE = (
    {
        "name": "Enjoy Maity",
        "initials": "EM",
        "email": "enjoy.maity@ericsson.com",
        "focus": "Automation lead - access, task failures, change requests",
    },
    {
        "name": "Karan Loomba",
        "initials": "KL",
        "email": "karan.k.loomba@ericsson.com",
        "focus": "Tool support - login, data and NIAM issues",
    },
)


@login_required(login_url="login")
@module_access("contact_us")
def contact_us_view(request):
    """Render the Contact Us page for the PS-CORE automation team."""
    ctx = _common_context(request)
    ctx["selected_option"] = "contact_us"
    ctx["contacts"] = CONTACT_PEOPLE
    return render(request, "dashboard/contact_us.html", ctx)


# @login_required(login_url="login")
# def night_execution_view(request):
#     """Render night execution page."""
#     ctx = _common_context(request)
#     ctx["selected_option"] = "night_execution"
#     return render(request, "dashboard/night_execution.html", ctx)


@login_required(login_url="login")
@module_access("night_spoc")
def night_spoc_view(request):
    """Render night SPOC dashboard scaffold."""
    ctx = _common_context(request)
    ctx["selected_option"] = "night_spoc"
    return render(request, "dashboard/night_spoc.html", ctx)


@login_required(login_url="login")
@module_access("cr_execution")
def cr_execution_view(request):
    """Render the CR Execution scaffold page."""
    ctx = _common_context(request)
    ctx["selected_option"] = "cr_execution"
    return render(request, "dashboard/cr_execution.html", ctx)


@login_required(login_url="login")
@module_access("itsm_tasks")
def itsm_tasks_view(request):
    """Render the ITSM Tasks scaffold page."""
    ctx = _common_context(request)
    ctx["selected_option"] = "itsm_tasks"
    return render(request, "dashboard/itsm_tasks.html", ctx)


@login_required(login_url="login")
@module_access("niam_ticket_status")
def niam_ticket_status_view(request):
    """Render the NIAM Ticket Status scaffold page."""
    ctx = _common_context(request)
    ctx["selected_option"] = "niam_ticket_status"
    return render(request, "dashboard/niam_ticket_status.html", ctx)


# ────────────────────────────────────────────────────────────────────────
# Region locks (cross-user, DB-backed, heartbeat via the 3s dashboard poll)
# ────────────────────────────────────────────────────────────────────────

def _parse_regions(raw):
    """Normalize a regions value (list or comma string) to known region keys."""
    from .utils.selected_regions import parse_regions

    return parse_regions(raw)


def _purge_expired_region_locks():
    try:
        RegionLock.objects.using("default").filter(
            expires_at__lte=timezone.now()
        ).delete()
    except Exception:
        logger.exception("Failed to purge expired region locks")


def _region_holder_name(lock):
    if not lock.locked_by_id:
        return "another user"
    user = lock.locked_by
    return user.get_full_name() or user.username


def _region_lock_map(user=None):
    """Return {region: {"locked", "mine", "by", "since"}} for every region."""
    _purge_expired_region_locks()
    result = {key: {"locked": False, "mine": False, "by": "", "since": ""} for key in REGION_KEYS}
    try:
        locks = (
            RegionLock.objects.using("default")
            .select_related("locked_by")
            .filter(expires_at__gt=timezone.now())
        )
        for lock in locks:
            if lock.region not in result:
                continue
            mine = bool(user is not None and user.is_authenticated and lock.locked_by_id == user.id)
            result[lock.region] = {
                "locked": True,
                "mine": mine,
                "by": _region_holder_name(lock),
                "since": _local_time(lock.locked_at, "%H:%M:%S"),
            }
    except Exception:
        logger.exception("Failed to read region lock map")
    return result


def _locked_by_others(user, regions):
    """Regions from *regions* currently locked by a different user."""
    if not regions:
        return []
    _purge_expired_region_locks()
    conflicts = []
    try:
        locks = (
            RegionLock.objects.using("default")
            .select_related("locked_by")
            .filter(region__in=regions, expires_at__gt=timezone.now())
        )
        for lock in locks:
            if lock.locked_by_id != user.id:
                conflicts.append({
                    "region": lock.region,
                    "locked_by": _region_holder_name(lock),
                })
    except Exception:
        logger.exception("Failed to evaluate region lock conflicts")
    return conflicts


@require_POST
@login_required(login_url="login")
@module_access_json("night_spoc")
@handle_exceptions
def acquire_region_locks(request):
    """Acquire (or renew) region locks for the current user."""
    regions = _parse_regions(request.POST.get("regions") or request.POST.get("region"))
    if not regions:
        return JsonResponse({
            "ok": False,
            "message": "No regions supplied.",
            "acquired": [],
            "conflicts": [],
            "locks": _region_lock_map(request.user),
        }, status=400)

    expires = timezone.now() + timedelta(seconds=REGION_LOCK_TTL_SECONDS)
    session_key = request.session.session_key or ""
    acquired, conflicts = [], []

    for region in regions:
        if _acquire_single_region_lock(request.user, region, session_key, expires):
            acquired.append(region)
        else:
            conflicts.extend(_locked_by_others(request.user, [region]))

    return JsonResponse({
        "ok": not conflicts,
        "acquired": acquired,
        "conflicts": conflicts,
        "locks": _region_lock_map(request.user),
        "ttl": REGION_LOCK_TTL_SECONDS,
    })


def _acquire_single_region_lock(user, region, session_key, expires):
    """
    Try to acquire/renew one region lock. Returns True on success, False when the
    region is held by another user. Safe under concurrent requests: the empty-row
    race is caught via an IntegrityError savepoint and retried as a conflict.
    """
    with transaction.atomic(using="default"):
        _purge_expired_region_locks()
        lock = (
            RegionLock.objects.using("default")
            .select_for_update()
            .filter(region=region)
            .first()
        )
        if lock is None:
            try:
                with transaction.atomic(using="default"):
                    RegionLock.objects.using("default").create(
                        region=region,
                        locked_by=user,
                        session_key=session_key,
                        expires_at=expires,
                    )
                return True
            except IntegrityError:
                # Another request inserted the same region first; fall through
                # and read the row to decide conflict vs. renewal.
                lock = (
                    RegionLock.objects.using("default")
                    .select_for_update()
                    .filter(region=region)
                    .first()
                )

        if lock is None:
            return False

        if lock.locked_by_id == user.id:
            lock.expires_at = expires
            lock.session_key = session_key
            lock.save(using="default", update_fields=["expires_at", "session_key"])
            return True
        return False


@require_POST
@login_required(login_url="login")
@module_access_json("night_spoc")
@handle_exceptions
def release_region_locks(request):
    """Release region locks owned by the current user (all or a subset)."""
    regions = _parse_regions(request.POST.get("regions") or request.POST.get("region"))
    qs = RegionLock.objects.using("default").filter(locked_by=request.user)
    if regions:
        qs = qs.filter(region__in=regions)
    try:
        released = qs.count()
        qs.delete()
    except Exception:
        logger.exception("Failed to release region locks")
        released = 0
    return JsonResponse({
        "ok": True,
        "released": released,
        "locks": _region_lock_map(request.user),
    })


@require_GET
@login_required(login_url="login")
@module_access_json("night_spoc")
@handle_exceptions
def region_lock_status(request):
    """Return the current region lock map (used by the frontend poll)."""
    return JsonResponse({
        "ok": True,
        "locks": _region_lock_map(request.user),
        "ttl": REGION_LOCK_TTL_SECONDS,
    })


@require_http_methods(["GET", "POST"])
@login_required(login_url="login")
@module_access_json("night_spoc")
@handle_exceptions
def region_selection(request):
    """Read or replace the persisted region selection for this session.

    CR Planning checkboxes and the Region CRs region tabs call POST. Locks are
    acquired/released separately, so closing a tab or losing a lock never clears
    the selection; logout (explicit or idle) flushes the session and clears it.
    """
    if request.method == "GET":
        return JsonResponse({
            "ok": True,
            "regions": get_selected_regions(request),
            "all_regions": list(REGION_KEYS),
        })

    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "message": "Invalid JSON body."}, status=400)
        raw = payload.get("regions", payload.get("region", []))
    else:
        raw = request.POST.get("regions", request.POST.get("region", ""))

    regions = set_selected_regions(request, raw)
    return JsonResponse({
        "ok": True,
        "regions": regions,
        "message": "Region selection updated.",
    })


def _validate_fetch_crs_date(date_str):
    """Ensure the Fetch CRs date has active CR rows for that night's execution.

    The picked date is the *night* date; the CRs execute on ``picked + 1`` (see
    fetch_crs_for_date), which is also where the NIAM access window belongs.
    """
    try:
        picked_date = parser.parse(date_str).date()
    except (ValueError, TypeError):
        raise ValidationException(
            "Invalid date format. Use YYYY-MM-DD.",
            title="Invalid Date Format"
        )

    execution_date = picked_date + timedelta(days=1)

    from .models import NIAMTicketGenerationTable

    in_niam = NIAMTicketGenerationTable.objects.filter(
        execution_date=execution_date
    ).exists()
    if in_niam:
        return

    in_selected = SelectedDateTable.objects.filter(
        execution_date=execution_date, is_active=True
    ).exists()
    in_master = MasterCRDatabase.objects.filter(
        execution_date=execution_date, is_active=True
    ).exists()

    if not (in_selected or in_master):
        # A common mistake is selecting the execution/CR-start date instead of
        # the night date. If the picked date itself has CRs, point the user to
        # the night that owns them instead of only saying "No Data".
        picked_has_crs = (
            SelectedDateTable.objects.filter(
                execution_date=picked_date, is_active=True
            ).exists()
            or MasterCRDatabase.objects.filter(
                execution_date=picked_date, is_active=True
            ).exists()
            or NIAMTicketGenerationTable.objects.filter(
                execution_date=picked_date
            ).exists()
        )
        hint = (
            f" CRs exist for {picked_date} itself; select "
            f"{picked_date - timedelta(days=1)} as the night date to work on "
            f"that night."
            if picked_has_crs
            else ""
        )
        raise NotFoundException(
            f"No CR found for the night of {picked_date} (they execute on "
            f"{execution_date}).{hint}",
            title="No Data",
        )


@require_POST
@login_required(login_url="login")
@handle_exceptions
def start_task(request, task_id):
    """
    Start a task for the *current user* in its own isolated runtime context.

    Multiple users may run the same task at the same time; each gets a private
    runtime (own status/logs/OTP events/output folder). Shared on-disk files are
    protected separately by advisory file locks inside the task modules.
    """
    global CURRENT_RUNNING_TASK

    try:
        task_id = int(task_id)
    except (ValueError, TypeError):
        raise ValidationException(
            "Task ID must be a valid integer.",
            title="Invalid Task ID"
        )

    task = _task_by_id(task_id)
    if not task:
        raise NotFoundException(
            f"Task with ID {task_id} not found.",
            title="Invalid Task"
        )

    # Parse date input
    selected_date = request.POST.get('date', '').strip()

    if task_id in [1, 2, NIAM_TASK_ID, FETCH_CRS_TASK_ID, RAISE_NIAM_TICKET_TASK_ID] and not selected_date:
        raise ValidationException(
            "Please select a Date before starting this task.",
            title="Missing Date"
        )

    try:
        datetime.strptime(selected_date, '%Y-%m-%d').date() if selected_date else None
    except ValueError:
        raise ValidationException(
            "Invalid date format. Use YYYY-MM-DD.",
            title="Invalid Date Format"
        )

    # Fetch CRs (NIAM Template Database): the selected date must already have
    # CR data before we rebuild SelectedDateTable / fetch NIAM rows. Raised
    # here (synchronously) so the page shows an error dialog immediately.
    if task_id == FETCH_CRS_TASK_ID:
        _validate_fetch_crs_date(selected_date)

    # Parse region input. The browser may only start tasks on regions that are
    # still persisted in this login session; a stale/tampered POST is rejected
    # before any task state is created.
    requested_regions = _parse_regions(
        request.POST.get('regions', request.POST.get('region', ''))
    )
    selected_regions = get_selected_regions(request)
    unselected = [r for r in requested_regions if r not in selected_regions]
    if unselected:
        raise ValidationException(
            "Select these region(s) on CR Planning before running this task: "
            + ", ".join(unselected) + ".",
            title="Region Not Selected",
        )

    if task_id in region_paths.REGION_TASK_IDS:
        # Task 9 is included in REGION_TASK_IDS, so its NIAM page POST is held
        # to exactly the same session-backed rule as tasks 1-5. No task can
        # fall back to DEFAULT_REGION from a stale or hand-edited form.
        region_values = [r for r in requested_regions if r in selected_regions]
        if not region_values:
            raise ValidationException(
                "Please select at least one region on CR Planning before starting this task.",
                title="Missing Region",
            )
    else:
        region_values = requested_regions

    # Enforce the region lock: a user may only run on regions nobody else holds.
    conflicts = _locked_by_others(request.user, region_values)
    if conflicts:
        names = ", ".join(f"{c['region']} (locked by {c['locked_by']})" for c in conflicts)
        raise ValidationException(
            f"Some selected region(s) are locked by another user: {names}.",
            title="Region Locked"
        )

    logger.info(
        "Starting task %s for user %s with regions: %s, date: %s",
        task_id, request.user.username, region_values, selected_date,
    )

    # Get user information
    user_email = request.user.email if request.user.is_authenticated else None
    user_name = getattr(request.user, 'employee_name', request.user.username if request.user.is_authenticated else None)
    user_id = request.user.id if request.user.is_authenticated else None

    # Load task module (pre-check the base module so errors surface immediately).
    task_module_path = TASK_MODULE_MAP.get(task_id)
    if not task_module_path:
        raise TaskExecutionException(
            f"Module not found for '{task['name']}'.",
            title="Module Not Found"
        )
    try:
        base_module = import_module(task_module_path)
    except Exception as exc:
        logger.error(f"Import failed for module {task_module_path}: {str(exc)}", exc_info=True)
        raise TaskExecutionException(
            f"Import failed for '{task_module_path}': {str(exc)}",
            title="Module Import Failed"
        )
    if not hasattr(base_module, "run_task"):
        raise TaskExecutionException(
            f"run_task() function missing in module '{task_module_path}'.",
            title="Missing Task Function"
        )

    # Refuse to overwrite a live runtime: the old thread would keep waiting on
    # its original events while the UI/iframe now points at the new run. The
    # check and insert happen atomically so two simultaneous start requests
    # cannot both pass the check and clobber each other's context.
    runtime = RUN_REGISTRY.begin_if_idle(user_id, task_id, ACTIVE_RUN_STATUSES)
    if runtime is None:
        raise ValidationException(
            "This task is already running. Wait for it to finish before starting it again.",
            title="Task Already Running",
        )
    runtime["status"] = "Running"
    if task_id in region_paths.REGION_TASK_IDS and selected_date and region_values:
        region_status.publish(
            task_id, selected_date, region_values, region_status.RUNNING
        )
    # Shared zero point for the NIAM timing checkpoints, set as soon as the
    # request is accepted so module-import/thread-start time is included too.
    runtime["_timing_start"] = time.monotonic()
    runtime["requires_auth"] = _requires_auth(task_id)
    runtime["run_dir"] = str(task_runtime.run_output_dir(runtime["run_key"]))
    runtime["logs"] = []
    runtime["username"] = request.user.username
    runtime["user_id"] = user_id

    # raw_report_file and planning_sheet are shared per night/region. Their
    # canonical paths are recorded on the run for traceability.
    runtime["selected_date"] = selected_date
    runtime["regions"] = region_values
    runtime["shared_inputs"] = task_runtime.shared_input_paths(
        selected_date, region_values
    )
    runtime["raw_report_file"] = runtime["shared_inputs"]["raw_report_file"]
    runtime["planning_sheet"] = runtime["shared_inputs"]["planning_sheet"]

    # NIAM workbooks follow the same region-based hierarchy as the other tasks.
    niam_night = (
        datetime.strptime(selected_date, "%Y-%m-%d")
        if selected_date
        else datetime.now()
    )
    niam_region = primary_region(region_values)
    runtime["niam_template_path"] = str(
        niam_template_path_for(niam_night, region=niam_region)
    )
    runtime["niam_output_path"] = str(
        niam_output_path_for(niam_night, region=niam_region)
    )

    # Persist ownership so downloads and logs stay scoped to this user + login.
    # Tasks 7-9 (NIAM) are synthetic UI entries and may not have a DB row yet.
    task_row, _ = AutomationTask.objects.using("default").get_or_create(
        sequence_no=task_id,
        defaults={
            "name": task["name"],
            "download_required": bool(task.get("download_required", False)),
        },
    )
    run_row = TaskRun.objects.using("default").create(
        task=task_row,
        triggered_by=request.user,
        session_key=request.session.session_key or "",
        run_key=runtime["run_key"],
        status="Running",
    )
    runtime["task_run_id"] = run_row.id

    CURRENT_RUNNING_TASK = task["name"]
    log_user(
        runtime,
        f"{task['name']}: task started by {request.user.username} "
        f"(user_id={user_id}, run_key={runtime['run_key']}) ---- {_timestamp()}",
    )

    def _runner():
        """Run the task in a background thread with isolated module globals."""
        global CURRENT_RUNNING_TASK
        # Playwright needs a Proactor loop on Windows; daphne switches the
        # policy to the Selector loop at import time (see utils/event_loop.py).
        from .utils.event_loop import ensure_windows_proactor_event_loop_policy

        ensure_windows_proactor_event_loop_policy()
        task_module = None
        thread_started = time.monotonic()
        log_user(
            runtime,
            f"{task['name']}: task thread started "
            f"(+{thread_started - runtime.get('_timing_start', thread_started):.2f}s) "
            f"---- {_timestamp()}",
        )
        try:
            task_module = task_runtime.load_fresh_module(task_module_path)
            if not hasattr(task_module, "run_task"):
                raise TaskExecutionException(
                    f"run_task() function missing in module '{task_module_path}'.",
                    title="Missing Task Function"
                )

            result = task_module.run_task(
                request=request,
                task=task,
                runtime=runtime,
                GLOBAL_LOGS=runtime["logs"],
                timestamp_fn=_timestamp,
                selected_date=selected_date,
                user_email=user_email,
                user_name=user_name,
                regions=region_values,
            )
            if not isinstance(result, dict):
                result = {"status": "Completed", "download_ready": False}

            runtime["status"] = result.get("status", "Completed")
            if task_id in region_paths.REGION_TASK_IDS and selected_date:
                final_status = (
                    region_status.COMPLETED
                    if runtime["status"] == "Completed"
                    else region_status.FAILED
                )
                region_status.publish(
                    task_id, selected_date, region_values, final_status
                )

            # Region-based tasks publish the artefact into every selected
            # region folder. Non-region tasks keep the private run copy.
            source = result.get("download_name") or runtime.get("download_name")
            if source:
                if task_id in region_paths.REGION_TASK_IDS:
                    published = region_paths.publish_region_output(
                        task_id, selected_date, region_values, source
                    )
                    if published:
                        runtime["download_name"] = published
                else:
                    isolated = task_runtime.isolate_output(runtime, source)
                    if isolated:
                        runtime["download_name"] = isolated
            runtime["download_ready"] = bool(
                result.get("download_ready", False) and runtime.get("download_name")
            )
            runtime["download_url"] = f"/download/task/{task_id}/" if runtime["download_ready"] else ""

            if result.get("counts"):
                runtime.update(result["counts"])

            message = result.get("message", f"{task['name']} completed successfully.")
            log_user(runtime, f"{task['name']}: {message} ---- {_timestamp()}")
            logger.info(f"Task {task_id} completed for user {user_id}: {message}")

        except Exception as exc:
            runtime["status"] = "Failed"
            if task_id in region_paths.REGION_TASK_IDS and selected_date:
                region_status.publish(
                    task_id, selected_date, region_values, region_status.FAILED
                )
            msg = f"{task['name']} failed: {str(exc)}"
            log_user(runtime, f"{msg} ---- {_timestamp()}")
            log_user(runtime, traceback.format_exc())
            logger.error(f"Task {task_id} failed for user {user_id}: {str(exc)}", exc_info=True)

        finally:
            # Persist final state against the authenticated owner's TaskRun.
            try:
                run_row.status = (
                    "Successful" if runtime["status"] == "Completed" else "Unsuccessful"
                )
                download_name = runtime.get("download_name") or ""
                run_row.output_file = Path(download_name).name if download_name else ""
                run_row.message = runtime.get("status", "")
                run_row.completed_at = timezone.now()
                _write_on_db_thread(
                    lambda: run_row.save(
                        update_fields=["status", "output_file", "message", "completed_at"]
                    )
                )
            except Exception:
                logger.exception("Failed to finalise TaskRun %s", run_row.id)
            finally:
                connection.close()

            # Safety: clear authentication flags and any read-only notice.
            runtime["otp_required"] = False
            runtime["password_required"] = False
            runtime["notice_required"] = False
            runtime["notice_text"] = ""
            # Drop the private module copy from sys.modules so repeated runs do
            # not accumulate unbounded module objects. The shared base module is
            # never removed (its name does not start with the per-run prefix).
            mod_name = getattr(task_module, "__name__", "")
            if mod_name.startswith("_cr_run_"):
                sys.modules.pop(mod_name, None)

    threading.Thread(
        target=_runner,
        name=f"task-{task_id}-user-{user_id}-{runtime['run_key'][:8]}",
        daemon=True,
    ).start()

    return JsonResponse({
        "ok": True,
        "task_id": task_id,
        "run_key": runtime["run_key"],
        "message": f"{task['name']} started successfully.",
        "status": runtime["status"],
        "requires_auth": runtime["requires_auth"],
        "otp_required": runtime["otp_required"],
        "password_required": runtime["password_required"],
    })


@require_POST
@login_required(login_url="login")
@handle_exceptions
def submit_otp(request, task_id):
    """Submit OTP for authentication."""
    try:
        task_id = int(task_id)
    except (ValueError, TypeError):
        raise ValidationException("Task ID must be a valid integer.")

    task = _task_by_id(task_id)
    if not task:
        raise NotFoundException(f"Task with ID {task_id} not found.")

    if not _requires_auth(task_id):
        raise ValidationException(
            "This task does not require OTP.",
            title="Invalid Task"
        )
    
    otp = request.POST.get("otp", "").strip()
    if not otp:
        raise ValidationException(
            "OTP is required.",
            title="Missing OTP"
        )

    run_key = request.POST.get("run_key", "").strip()
    if not run_key:
        raise ValidationException(
            "The run identifier is missing. Reload the page and start the task again.",
            title="Stale Run"
        )

    runtime = RUN_REGISTRY.get(request.user.id, task_id, run_key)
    if runtime is None:
        raise NotFoundException(
            "No active run found for this task. Please start the task again.",
            title="No Active Run"
        )
    if not runtime.get("otp_required"):
        raise ValidationException(
            "OTP is no longer required for this run.",
            title="Stale OTP"
        )

    runtime["otp"] = otp
    runtime["otp_required"] = False

    otp_event = runtime.get("otp_event")
    if otp_event is not None:
        otp_event.set()

    log_user(
        runtime,
        f"{task['name']}: OTP received via API "
        f"(user_id={request.user.id}, run_key={run_key}, "
        f"event_id={id(otp_event)}) ---- {_timestamp()}",
    )
    logger.info(
        "OTP received for task %s user_id=%s run_key=%s",
        task_id, request.user.id, run_key,
    )

    return JsonResponse({
        "ok": True,
        "message": "OTP submitted successfully."
    })


@require_POST
@login_required(login_url="login")
@handle_exceptions
def submit_password(request, task_id):
    """Submit password for authentication."""
    try:
        task_id = int(task_id)
    except (ValueError, TypeError):
        raise ValidationException("Task ID must be a valid integer.")

    task = _task_by_id(task_id)
    if not task:
        raise NotFoundException(f"Task with ID {task_id} not found.")

    if not _requires_auth(task_id):
        raise ValidationException(
            "This task does not require a password.",
            title="Invalid Task"
        )

    password = request.POST.get("password", "").strip()
    if not password:
        raise ValidationException(
            "Password is required.",
            title="Missing Password"
        )

    run_key = request.POST.get("run_key", "").strip()
    if not run_key:
        raise ValidationException(
            "The run identifier is missing. Reload the page and start the task again.",
            title="Stale Run"
        )

    runtime = RUN_REGISTRY.get(request.user.id, task_id, run_key)
    if runtime is None:
        raise NotFoundException(
            "No active run found for this task. Please start the task again.",
            title="No Active Run"
        )
    if not runtime.get("password_required"):
        raise ValidationException(
            "Password is no longer required for this run.",
            title="Stale Password"
        )

    runtime["password"] = password
    runtime["password_required"] = False

    pwd_event = runtime.get("pwd_event")
    if pwd_event is not None:
        pwd_event.set()

    log_user(
        runtime,
        f"{task['name']}: Password received via API "
        f"(user_id={request.user.id}, run_key={run_key}, "
        f"event_id={id(pwd_event)}) ---- {_timestamp()}",
    )
    logger.info(
        "Password received for task %s user_id=%s run_key=%s",
        task_id, request.user.id, run_key,
    )

    return JsonResponse({
        "ok": True,
        "message": "Password submitted successfully."
    })


@require_GET
@login_required(login_url="login")
def task_dashboard_data(request):
    """Get dashboard data for all tasks, scoped to the requesting user.

    When ``date`` and ``regions`` are supplied (the CR Planning page), a
    download is ready only if the artefact exists for *every* selected region.
    This deliberately does not depend on the task status flag.
    """
    requested_date = request.GET.get("date", "").strip()
    requested_regions = effective_regions(request, request.GET.get("regions", ""))
    check_region_files = bool(requested_date and requested_regions)
    cr_planning_page = request.GET.get("cr_planning") == "1"

    tasks = []
    for task in _build_tasks_for_ui(request.user.id, include_niam=True):
        task_id = task["id"]
        requires_auth = _requires_auth(task_id)
        status = task["status"]
        runtime_ctx = RUN_REGISTRY.peek(request.user.id, task_id)
        own_run_active = bool(
            runtime_ctx and runtime_ctx.get("status") in ACTIVE_RUN_STATUSES
        )
        if own_run_active:
            # Auth waits are per-run UI state; a shared region marker must not
            # hide "Waiting for Password/OTP/Sign-in Approval" for this user.
            status = runtime_ctx["status"]
        download_ready = task["download_ready"]
        download_name = task["download_name"]
        if task_id in region_paths.REGION_TASK_IDS:
            if check_region_files:
                download_ready = region_paths.all_region_files_ready(
                    task_id, requested_date, requested_regions
                )
            elif cr_planning_page:
                # No date/regions selected on CR Planning: there is no AND
                # condition to satisfy, so never expose a download button.
                download_ready = False
            if check_region_files and status not in ACTIVE_RUN_STATUSES:
                # Badge follows what any user did for these regions, not the
                # viewing user's own run: AND across every selected region.
                # Per-run auth waits keep priority so the user can see why no
                # iframe opened and the task appears stuck.
                status = region_status.combined_status(
                    task_id, requested_date, requested_regions
                )
            if check_region_files and download_ready:
                primary_path = region_paths.task_output_path(
                    task_id, requested_date, requested_regions[0]
                )
                if primary_path:
                    download_name = str(primary_path)
                    if runtime_ctx:
                        runtime_ctx["download_name"] = download_name
                        runtime_ctx["download_ready"] = True
                        # Keep the run metadata in step with the filters that
                        # produced this download_name; stale regions would make
                        # the download endpoint's AND check reject a valid file.
                        runtime_ctx["selected_date"] = requested_date
                        runtime_ctx["regions"] = list(requested_regions)
        download_url = f"/download/task/{task_id}/"
        if check_region_files and download_ready:
            # Region artefacts are shared by every logged-in user, so the link
            # must carry the filters that made it visible. A second user has no
            # in-memory run of their own to fall back on.
            download_url += "?" + urlencode({
                "date": requested_date,
                "regions": ",".join(requested_regions),
            })
        tasks.append({
            "id": task_id,
            "status": status,
            "download_ready": download_ready,
            "download_name": download_name,
            "download_url": download_url if download_ready else "",
            "total_crs": task["total_crs"],
            "north_crs": task["north_crs"],
            "west_crs": task["west_crs"],
            "east_crs": task["east_crs"],
            "south_crs": task["south_crs"],
            "requires_auth": requires_auth,
            "otp_required": bool(task.get("otp_required", False)) if requires_auth else False,
            "password_required": bool(task.get("password_required", False)) if requires_auth else False,
            # Read-only notice (e.g. Microsoft Authenticator sign-in code).
            # NIAM tasks do not use TASKS_REQUIRING_AUTH, so these are not gated.
            "notice_required": bool(task.get("notice_required", False)),
            "notice_text": task.get("notice_text", "") or "",
            # Blocking dialog (e.g. missing/wrong NIAM credentials). The
            # frontend dedupes these by task id + run_key + alert_seq.
            "alert_required": bool(task.get("alert_required", False)),
            "alert_title": task.get("alert_title", "") or "",
            "alert_text": task.get("alert_text", "") or "",
            "alert_seq": int(task.get("alert_seq", 0) or 0),
            "run_key": task.get("run_key", "") or "",
            "is_active": own_run_active,
        })

    running_tasks = _running_tasks_for(request.user.id)
    return JsonResponse({
        "running_task": (
            running_tasks[-1]["name"]
            if running_tasks
            else "No task is running currently."
        ),
        "running_tasks": running_tasks,
        "logs": [_split_log(x) for x in _user_logs(request)],
        "tasks": tasks,
        "user_name": request.user.get_full_name() or request.user.username,
        "user_role": getattr(request.user, "role", ""),
        "user_email": request.user.email,
    })


@require_GET
@login_required(login_url='login')
@handle_exceptions
def download_task_output(request, task_id):
    """Download a task output for the requesting user.

    Region artefacts live in shared folders: once the file exists for every
    selected region, any logged-in user may download it, even if they never
    started the task themselves. Private/legacy ``task_runs`` copies still
    require the requesting user's own active TaskRun.
    """
    try:
        task_id = int(task_id)
    except (ValueError, TypeError):
        raise ValidationException("Task ID must be a valid integer.")

    task = _task_by_id(task_id)
    if not task:
        raise NotFoundException(f"Task with ID {task_id} not found.")

    runtime = RUN_REGISTRY.peek(request.user.id, task_id)

    # CR Planning carries the filters on the link, so a simultaneous user can
    # resolve the shared artefact without a run of their own in RUN_REGISTRY.
    requested_date = request.GET.get("date", "").strip()
    # A download link may narrow the persisted selection, but a hand-edited URL
    # must never widen it into regions the user has not selected.
    requested_regions = effective_regions(request, request.GET.get("regions", ""))

    # A shared region artefact is owned by the run that produced it, not by the
    # session downloading it. Resolve it before any per-run ownership check so
    # a stale/different session cannot turn a valid shared file into "Access
    # Denied".
    shared_path = None
    consolidated_path = None
    if (
        task_id in region_paths.REGION_TASK_IDS
        and requested_date
        and requested_regions
    ):
        if not region_paths.all_region_files_ready(
            task_id, requested_date, requested_regions
        ):
            raise NotFoundException(
                "The output file is not available for all selected regions.",
                title="File Not Ready"
            )
        if task_id in (2, 3, 4, 5):
            # These tasks write one artefact per selected region; the Download
            # button asks for a consolidated file/zip under the requesting
            # user's own folder tree.
            consolidated_path = consolidated_downloads.build_consolidated_output(
                task_id, requested_date, requested_regions, request.user.username
            )
            if consolidated_path is None:
                raise NotFoundException(
                    "The consolidated output could not be built. "
                    "Make sure every selected region has completed files.",
                    title="File Not Ready"
                )
        else:
            shared_path = region_paths.task_output_path(
                task_id, requested_date, requested_regions[0]
            )

    if consolidated_path is not None:
        file_path = str(consolidated_path)
    elif shared_path is not None:
        file_path = str(shared_path)
    else:
        if not runtime:
            raise NotFoundException(
                "No active run found for this task. Please start the task again.",
                title="No Active Run"
            )

        # Private/legacy per-run copies stay tied to this user's login session.
        owned = TaskRun.objects.using("default").filter(
            triggered_by=request.user,
            session_key=request.session.session_key or "",
            run_key=runtime["run_key"],
        ).exists()
        if not owned:
            raise NotFoundException(
                "You do not have access to this file.",
                title="Access Denied"
            )

        # A run may not be reused in a session where its regions were unchecked.
        runtime_regions_raw = _parse_regions(runtime.get("regions"))
        current_selection = get_selected_regions(request)
        unselected_run_regions = [
            r for r in runtime_regions_raw if r not in current_selection
        ]
        if unselected_run_regions:
            raise NotFoundException(
                "That run used region(s) no longer selected on CR Planning: "
                + ", ".join(unselected_run_regions) + ".",
                title="Region Not Selected",
            )

        file_path = runtime.get("download_name")
        if not file_path or not runtime.get("download_ready"):
            raise NotFoundException(
                "No file is available for download yet.",
                title="File Not Ready"
            )

        # Older per-user runs must still satisfy the AND condition.
        runtime_regions = effective_regions(request, runtime.get("regions"))
        if (
            task_id in region_paths.REGION_TASK_IDS
            and runtime.get("selected_date")
            and runtime_regions
            and not region_paths.all_region_files_ready(
                task_id, runtime["selected_date"], runtime_regions
            )
        ):
            raise NotFoundException(
                "The output file is not available for all selected regions.",
                title="File Not Ready"
            )

    path_obj = Path(file_path)
    if not path_obj.exists() or path_obj.is_dir():
        raise NotFoundException(
            "The requested file could not be found on the server.",
            title="File Not Found"
        )

    # Region outputs live under HOST_DOWNLOAD_FOLDER; older runs may still use
    # the private task_runs copy. Allow both, never an arbitrary filesystem path.
    allowed_roots = [Path(settings.HOST_DOWNLOAD_FOLDER)]
    if runtime:
        allowed_roots.append(
            Path(settings.MEDIA_ROOT) / "task_runs" / runtime["run_key"]
        )
    try:
        resolved_path = path_obj.resolve()
        inside_allowed_root = any(
            root.resolve() in resolved_path.parents for root in allowed_roots
        )
    except OSError:
        inside_allowed_root = False
    if not inside_allowed_root:
        raise NotFoundException("Invalid download path.", title="Access Denied")

    logger.info(f"Downloading task {task_id} output for user {request.user.username}: {path_obj.name}")

    return FileResponse(
        open(path_obj, "rb"),
        as_attachment=True,
        filename=path_obj.name,
    )


REGION_FIELD_MAP = {
    "north": "north_crs",
    "west": "west_crs",
    "east": "east_crs",
    "south": "south_crs",
}


@require_GET
@login_required(login_url="login")
@module_access_json("cr_planning")
@handle_exceptions
def filter_region_crs(request):
    """Filter CRs by region and date."""
    date_str = request.GET.get("date", "").strip()
    # The persisted selection is the authority. A query string may narrow it,
    # but never widen it (stale browser state or a hand-edited URL).
    selected_regions = effective_regions(request, request.GET.get("regions", ""))

    empty_counts = {
        "total_crs": 0,
        "north_crs": 0,
        "west_crs": 0,
        "east_crs": 0,
        "south_crs": 0,
    }
    counts_all = empty_counts.copy()
    counts_planned = empty_counts.copy()

    empty_rows: list = []

    if not date_str or not selected_regions:
        return JsonResponse({
            "ok": True,
            "counts_all": counts_all,
            "counts_planned": counts_planned,
            "rows": empty_rows,
            "cr_rows": empty_rows,
        })

    try:
        filter_date = datetime.strptime(date_str, "%Y-%m-%d").date() + timedelta(days=1)
    except ValueError:
        raise ValidationException(
            "Invalid date format. Use YYYY-MM-DD.",
            title="Invalid Date"
        )

    # Get counts for each region
    for region_key in selected_regions:
        field_name = REGION_FIELD_MAP.get(region_key)
        if not field_name:
            continue

        # Count all CRs by execution date
        count_all = MasterCRDatabase.objects.filter(
            execution_date=filter_date,
            region__iexact=region_key,
            is_active=True,
        ).count()
        counts_all[field_name] = count_all

        # Count planned CRs
        count_planned = MasterCRDatabase.objects.filter(
            execution_date=filter_date,
            region__iexact=region_key,
            planning_status__iexact="planned",
            is_active=True,
        ).count()
        counts_planned[field_name] = count_planned

    counts_all["total_crs"] = sum([
        counts_all["north_crs"],
        counts_all["west_crs"],
        counts_all["east_crs"],
        counts_all["south_crs"]
    ])

    counts_planned["total_crs"] = sum([
        counts_planned["north_crs"],
        counts_planned["west_crs"],
        counts_planned["east_crs"],
        counts_planned["south_crs"]
    ])

    # Return the backend CR rows themselves so the CR Planning page can refresh
    # its table from MasterCRDatabase, not from stale browser state.
    region_filter = Q(
        *[Q(region__iexact=region) for region in selected_regions],
        _connector=Q.OR,
    )
    row_fields = (
        "cr_no",
        "execution_date",
        "region",
        "circle",
        "priority",
        "planning_status",
        "niam_ticket_required",
        "niam_node_type",
        "node_details",
        "activity_description",
    )
    cr_rows = list(
        MasterCRDatabase.objects.filter(
            region_filter,
            execution_date=filter_date,
            is_active=True,
        )
        .order_by("region", "cr_no")
        .values(*row_fields)[:2000]
    )

    logger.info(
        "Filtered %s CR rows for date %s, regions %s",
        len(cr_rows), date_str, selected_regions,
    )

    return JsonResponse({
        "ok": True,
        "date": date_str,
        "regions": selected_regions,
        "counts_all": counts_all,
        "counts_planned": counts_planned,
        "rows": cr_rows,
        "cr_rows": cr_rows,
    })


@xframe_options_sameorigin
@login_required(login_url="login")
def playwright_auth_iframe(request):
    """Handle OTP authentication via an iframe bound to one exact run."""
    logger.debug("playwright_auth_iframe called with method=%s", request.method)

    if request.method == 'POST':
        form = TwoFactorAuthForm(request.POST)

        if form.is_valid():
            try:
                task_id = int(form.cleaned_data['task_id'])
                two_factor_code = form.cleaned_data['two_factor_code']
                run_key = (form.cleaned_data.get('run_key') or '').strip()

                if not _requires_auth(task_id):
                    logger.warning("Task %s does not require auth", task_id)
                    return render(
                        request,
                        'dashboard/iframe_form.html',
                        {'form': form, 'error': 'This task does not require OTP.'},
                    )

                runtime = RUN_REGISTRY.get(request.user.id, task_id, run_key)
                if runtime is None or not runtime.get("otp_required"):
                    logger.warning(
                        "Stale OTP submission task=%s run_key=%s otp_required=%s",
                        task_id, run_key,
                        bool(runtime and runtime.get("otp_required")),
                    )
                    return render(
                        request,
                        'dashboard/iframe_form.html',
                        {
                            'form': form,
                            'error': 'This task run is no longer waiting for OTP. Start the task again.',
                        },
                    )

                runtime["otp"] = two_factor_code
                runtime["otp_required"] = False

                otp_event = runtime.get("otp_event")
                if otp_event is not None:
                    otp_event.set()

                log_user(
                    runtime,
                    f"Task ID {task_id}: OTP received via iframe "
                    f"(user_id={request.user.id}, run_key={run_key}, "
                    f"event_id={id(otp_event)}) ---- {_timestamp()}",
                )
                logger.info(
                    "OTP event set for task %s user_id=%s run_key=%s",
                    task_id, request.user.id, run_key,
                )

                return render(request, 'dashboard/iframe_success.html')

            except ValueError as exc:
                logger.error("Invalid task_id: %s", exc)
                return render(
                    request,
                    'dashboard/iframe_form.html',
                    {'form': form, 'error': 'Invalid task identifier.'},
                )
        else:
            logger.warning("Invalid form submission: %s", form.errors.as_json())
            return render(
                request,
                'dashboard/iframe_form.html',
                {
                    'form': form,
                    'error': 'This OTP submission is stale. Reload the page and start the task again.',
                },
            )

    task_id = request.GET.get('task_id', '')
    run_key = request.GET.get('run_key', '')
    form = TwoFactorAuthForm(initial={'task_id': task_id, 'run_key': run_key})

    return render(request, 'dashboard/iframe_form.html', {'form': form})


@xframe_options_sameorigin
@login_required(login_url="login")
def playwright_password_iframe(request):
    """Handle password authentication via an iframe bound to one exact run."""
    logger.debug("playwright_password_iframe called with method=%s", request.method)

    if request.method == 'POST':
        form = PasswordAuthForm(request.POST)

        if form.is_valid():
            try:
                task_id = int(form.cleaned_data['task_id'])
                password = form.cleaned_data['password']
                run_key = (form.cleaned_data.get('run_key') or '').strip()

                if not _requires_auth(task_id):
                    logger.warning("Task %s does not require auth", task_id)
                    return render(
                        request,
                        'dashboard/password_form.html',
                        {'form': form, 'error': 'This task does not require a password.'},
                    )

                runtime = RUN_REGISTRY.get(request.user.id, task_id, run_key)
                if runtime is None or not runtime.get("password_required"):
                    logger.warning(
                        "Stale password submission task=%s run_key=%s password_required=%s",
                        task_id, run_key,
                        bool(runtime and runtime.get("password_required")),
                    )
                    return render(
                        request,
                        'dashboard/password_form.html',
                        {
                            'form': form,
                            'error': 'This task run is no longer waiting for a password. Start the task again.',
                        },
                    )

                runtime["password"] = password
                runtime["password_required"] = False

                pwd_event = runtime.get("pwd_event")
                if pwd_event is not None:
                    pwd_event.set()

                log_user(
                    runtime,
                    f"Task ID {task_id}: Password received via iframe "
                    f"(user_id={request.user.id}, run_key={run_key}, "
                    f"event_id={id(pwd_event)}) ---- {_timestamp()}",
                )
                logger.info(
                    "Password event set for task %s user_id=%s run_key=%s",
                    task_id, request.user.id, run_key,
                )

                return render(request, 'dashboard/iframe_success.html')

            except ValueError as exc:
                logger.error("Invalid task_id: %s", exc)
                return render(
                    request,
                    'dashboard/password_form.html',
                    {'form': form, 'error': 'Invalid task identifier.'},
                )
        else:
            logger.warning("Invalid form submission: %s", form.errors.as_json())
            return render(
                request,
                'dashboard/password_form.html',
                {
                    'form': form,
                    'error': 'This password submission is stale. Reload the page and start the task again.',
                },
            )

    task_id = request.GET.get('task_id', '')
    run_key = request.GET.get('run_key', '')
    form = PasswordAuthForm(initial={'task_id': task_id, 'run_key': run_key})

    return render(request, 'dashboard/password_form.html', {'form': form})


@xframe_options_sameorigin
def playwright_notice_iframe(request):
    """Show the Microsoft Authenticator sign-in code while approval is pending.

    This iframe is read-only: the Playwright thread sets ``notice_required`` /
    ``notice_text`` on the task runtime while the "Approve sign in" prompt is
    visible and clears them once it disappears. The template polls the task
    dashboard API and asks the parent window to close the modal when the
    notice is no longer needed.
    """
    logger.debug(f"playwright_notice_iframe called with method={request.method}")

    task_id = request.GET.get('task_id', '') or None
    try:
        task_id = int(task_id) if task_id is not None else None
    except (TypeError, ValueError):
        task_id = None
    run_key = (request.GET.get('run_key', '') or '').strip()

    notice_text = ""
    status = "Waiting for Sign-in Approval"

    if task_id is not None and request.user.is_authenticated:
        runtime = RUN_REGISTRY.get(request.user.id, task_id, run_key)
        if runtime:
            notice_text = runtime.get("notice_text", "") or ""
            status = runtime.get("status", status) or status

    return render(
        request,
        'dashboard/iframe_notice.html',
        {
            'task_id': task_id,
            'run_key': run_key,
            'notice_text': notice_text,
            'status': status,
        },
    )


@xframe_options_sameorigin
def playwright_alert_iframe(request):
    """Show a blocking alert dialog (e.g. missing/wrong NIAM credentials).

    The Playwright thread sets ``alert_required`` / ``alert_title`` /
    ``alert_text`` on the task runtime when the NIAM login fails because the
    saved user ID / password is missing or rejected. Like the password, OTP and
    notice iframes, this page is loaded inside the shared auth overlay. It
    polls the task dashboard API and asks the parent window to close the modal
    when the alert is no longer set (e.g. a new run started).
    """
    logger.debug(f"playwright_alert_iframe called with method={request.method}")

    task_id = request.GET.get('task_id', '') or None
    try:
        task_id = int(task_id) if task_id is not None else None
    except (TypeError, ValueError):
        task_id = None
    run_key = (request.GET.get('run_key', '') or '').strip()

    alert_title = "Attention"
    alert_text = ""

    if task_id is not None and request.user.is_authenticated:
        runtime = RUN_REGISTRY.get(request.user.id, task_id, run_key)
        if runtime:
            alert_title = runtime.get("alert_title", "") or alert_title
            alert_text = runtime.get("alert_text", "") or ""

    return render(
        request,
        'dashboard/iframe_alert.html',
        {
            'task_id': task_id,
            'run_key': run_key,
            'alert_title': alert_title,
            'alert_text': alert_text,
        },
    )


@require_GET
@login_required(login_url="login")
@handle_exceptions
def fetch_current_date_crs(request):
    """Fetch CRs for a specific date."""
    date_str = request.GET.get("date", "").strip()
    if not date_str:
        raise ValidationException(
            "Date is required.",
            title="Missing Date"
        )

    try:
        parsed_date = parser.parse(date_str).date()
    except (ValueError, TypeError):
        raise ValidationException(
            "Invalid date format.",
            title="Invalid Date"
        )

    # Try to get from SelectedDateTable first
    result = list(
        SelectedDateTable.objects.filter(
            execution_date=parsed_date,
            is_active=True
        ).values(*settings.SELECTED_DATE_TABLE_FIELDS)
    )

    if result:
        logger.info(f"Found {len(result)} CRs in SelectedDateTable for {parsed_date}")
        return JsonResponse({
            "ok": True,
            "date": date_str,
            "fields": settings.SELECTED_DATE_TABLE_FIELDS,
            "rows": result,
        }, encoder=DjangoJSONEncoder)
    else:
        # Clear and repopulate from MasterCRDatabase
        SelectedDateTable.objects.all().delete()
        objects = list(
            MasterCRDatabase.objects.filter(
                execution_date=parsed_date,
                is_active=True
            ).values(*settings.SELECTED_DATE_TABLE_FIELDS)
        )
        
        if not objects:
            raise NotFoundException(
                f"No CR found for the selected date {date_str}.",
                title="No Data"
            )

        # Bulk create in SelectedDateTable
        SelectedDateTable.objects.bulk_create([
            SelectedDateTable(**obj) for obj in objects
        ])
        
        logger.info(f"Created {len(objects)} CRs in SelectedDateTable for {parsed_date}")
        
        return JsonResponse({
            "ok": True,
            "date": date_str,
            "fields": settings.SELECTED_DATE_TABLE_FIELDS,
            "rows": objects,
        }, encoder=DjangoJSONEncoder)


@handle_exceptions
def update_hygiene_check(cr_no):
    """Update hygiene check status for a CR."""
    if not cr_no:
        raise ValidationException(
            "CR number is required.",
            title="Missing CR"
        )

    try:
        validate_cr_exists(cr_no)
        result = update_cr_flag_atomic(cr_no, "CR_Hygiene_Checks", "Passed")
        logger.info(f"Updated hygiene check for CR {cr_no}")
        return {"status": "success", "data": result}
    except Exception as e:
        logger.error(f"Failed to update hygiene check for CR {cr_no}: {str(e)}", exc_info=True)
        raise DatabaseException(
            f"Failed to update hygiene check: {str(e)}",
            title="Update Failed"
        )


@require_GET
@login_required(login_url="login")
def check_replica_sync_status(request, sync_id):
    """Check replica sync status (placeholder implementation)."""
    try:
        sync_id = str(sync_id).strip()
        if not sync_id:
            raise ValidationException("Sync ID is required.")
        
        logger.debug(f"Checking sync status for {sync_id}")
        
        # Placeholder: sync not implemented yet, always return complete
        # so the frontend polling loop doesn't hang forever
        return JsonResponse({
            'ok': True,
            'sync_id': sync_id,
            'status': 'complete',
            'ready': True,
            'progress_percentage': 100,
        })
        
    except ValidationException as e:
        return JsonResponse(e.to_dict(), status=e.status_code)
    except Exception as e:
        logger.error(f"Error checking sync status: {str(e)}")
        return JsonResponse({
            'ok': False,
            'message': 'Failed to check sync status'
        }, status=500)


import types

def _make_serializable(obj):
    if isinstance(obj, (types.GeneratorType, map, filter, zip)):
        return list(obj)
    if isinstance(obj, dict):
        return {k: _make_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_make_serializable(v) for v in obj]
    return obj


@login_required(login_url="login")
@module_access("dashboard")
def dashboard_view(request):
    ctx = _common_context(request)
    ctx["selected_option"] = "dashboard"

    # ctx["dashboard_options"] = [
    #     {
    #         "key": "vendor_wise",
    #         "label": "Vendor Wise",
    #         "description": "Review Vendor wise CR distribution and planning analysis.",
    #     },
    #     {
    #         "key": "cr_success_rate",
    #         "label": "CR Success Rate",
    #         "description": "Review Successful, Cancelled and Rollback CR outcomes.",
    #     },
    #     {
    #         "key": "team_performance",
    #         "label": "Team Performance",
    #         "description": "Review CR workload and execution performance by team.",
    #     },
    #     {
    #         "key": "automation_cr",
    #         "label": "Automation CR",
    #         "description": "Review Automation coverage and CR analysis.",
    #     },
    # ]

    ctx["dashboard_options"] = [
        {
            "key": "vendor_wise_analysis",
            "label": "Vendor Wise",
            "description": "Review Vendor wise CR distribution and planning analysis.",
            "url_name": "vendor_wise_analysis",
        },
        {
            "key": "cr_success_rate_analysis",
            "label": "CR Success Rate",
            "description": "Review Successful, Cancelled and Rollback CR outcomes.",
            "url_name": "cr_success_rate_analysis",
        },
        {
            "key": "team_performance_analysis",
            "label": "Team Performance",
            "description": "Review CR workload and execution performance by team.",
            "url_name": "team_performance_analysis"
        },
        {
            "key": "automation_cr_analysis",
            "label": "Automation CR",
            "description": "Review Automation coverage and CR analysis.",
            "url_name": "automation_cr_analysis"
        },
    ]

    return render(request, "dashboard/dashboard.html", ctx)


# ────────────────────────────────────────────────────────────────
# Operations admin dashboard (/admin/)
#
# Replaces the default Django admin index with a control-room view of the
# current night; Django's model CRUD admin stays reachable at /admin/models/.
# ────────────────────────────────────────────────────────────────

ADMIN_REGION_KEYS = ("north", "west", "east", "south")

ADMIN_TASK_HEALTH_COLUMNS = (
    ("CR_Hygiene_Checks", "CR Hygiene Checks (Non-BPMS)"),
    ("Install_Test_Plan_Downloads", "Install/Test Plans"),
    ("MOP_Attachment", "MOP Attachment"),
    ("CR_Approvals", "CR Approvals"),
)


def _classify_cr_status(raw):
    """Bucket one CRWiseStatus value into success / failed / pending."""
    value = str(raw or "").strip().lower()
    if value == "success":
        return "success"
    if value in ("unsuccess", "unsuccessful", "failed", "fail", "failure"):
        return "failed"
    return "pending"


def _admin_user_options():
    """Users the admin can inspect in the user-log viewer."""
    users = []
    seen = set()
    for row in (
        UserManagement.objects.using("default")
        .filter(is_active=True)
        .order_by("username")
        .values("username", "employee_name", "role")
    ):
        username = str(row.get("username") or "").strip()
        if not username or username in seen:
            continue
        seen.add(username)
        users.append({
            "username": username,
            "employee_name": row.get("employee_name") or "",
            "role": row.get("role") or "",
        })

    # Keep logs from deactivated/renamed accounts reachable too; the file name
    # is the same sanitised username the writer uses.
    log_dir = Path(settings.LOGS_DIR) / "user_logs"
    if log_dir.is_dir():
        for path in sorted(log_dir.glob("*.log")):
            username = path.stem
            if username and username not in seen:
                seen.add(username)
                users.append({
                    "username": username,
                    "employee_name": "",
                    "role": "",
                })
    return users


def _safe_log_username(username):
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(username).strip()).strip("_.")


def _read_user_log(username, limit=200):
    """Return (lines, source) for one user's log, newest last."""
    safe_name = _safe_log_username(username)
    if not safe_name:
        return [], "none"

    log_path = Path(settings.LOGS_DIR) / "user_logs" / f"{safe_name}.log"
    lines = []
    if log_path.is_file():
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
                lines = [
                    line.rstrip("\r\n")
                    for line in deque(handle, maxlen=max(1, int(limit)))
                ]
        except OSError:
            lines = []

    if lines:
        return lines, "file"

    # Fall back to the persisted TaskLog rows when the per-user file is gone.
    try:
        rows = list(
            TaskLog.objects.using("default")
            .filter(run__triggered_by__username=username)
            .order_by("-created_at")[: max(1, int(limit))]
        )
    except Exception:
        rows = []

    for row in reversed(rows):
        created = _local_time(row.created_at)
        lines.append(f"{created} [{username}] {row.message}")
    return lines, ("database" if lines else "none")


def _admin_dashboard_snapshot(request):
    """One operational snapshot, shared by the page render and the JSON API."""
    night = None
    raw_date = request.GET.get("date", "").strip()
    if raw_date:
        try:
            night = parser.parse(raw_date).date()
        except (ValueError, TypeError):
            night = None
    if night is None:
        night = SelectedDateTable.objects.using("default").filter(
            is_active=True
        ).aggregate(latest=Max("execution_date"))["latest"]
    if night is None:
        night = CRWiseStatus.objects.using("default").filter(
            is_active=True
        ).aggregate(latest=Max("execution_date"))["latest"]

    total_crs = 0
    planned_crs = 0
    if night is not None:
        planning_values = SelectedDateTable.objects.using("default").filter(
            execution_date=night, is_active=True
        ).values_list("planning_status", flat=True)
        planning = [str(value or "").strip().lower() for value in planning_values]
        total_crs = len(planning)
        planned_crs = sum(1 for value in planning if value == "planned")

    status_rows = []
    if night is not None:
        status_rows = list(
            CRWiseStatus.objects.using("default").filter(
                execution_date=night, is_active=True
            ).values("region", *[key for key, _ in ADMIN_TASK_HEALTH_COLUMNS])
        )

    health = {
        key: {"success": 0, "failed": 0, "pending": 0}
        for key, _ in ADMIN_TASK_HEALTH_COLUMNS
    }
    region_counts = {region: 0 for region in ADMIN_REGION_KEYS}
    region_health = {
        region: {
            key: {"success": 0, "failed": 0, "pending": 0}
            for key, _ in ADMIN_TASK_HEALTH_COLUMNS
        }
        for region in ADMIN_REGION_KEYS
    }
    for row in status_rows:
        region = str(row.get("region") or "").strip().lower()
        if region in region_counts:
            region_counts[region] += 1
        for key, _ in ADMIN_TASK_HEALTH_COLUMNS:
            bucket = _classify_cr_status(row.get(key))
            health[key][bucket] += 1
            if region in region_health:
                region_health[region][key][bucket] += 1

    _purge_expired_region_locks()
    lock_map = {}
    for row in RegionLock.objects.using("default").values(
        "region",
        "locked_by__username",
        "locked_by__employee_name",
        "expires_at",
    ):
        region = str(row.get("region") or "").strip().lower()
        holder = (
            row.get("locked_by__employee_name")
            or row.get("locked_by__username")
            or "another user"
        )
        lock_map[region] = {
            "locked_by": holder,
            "expires_at": row.get("expires_at"),
        }

    regions = [
        {
            "region": region,
            "label": region.capitalize(),
            "total": region_counts[region],
            "locked_by": lock_map.get(region, {}).get("locked_by", ""),
            "tasks": [
                {"key": key, "label": label, **region_health[region][key]}
                for key, label in ADMIN_TASK_HEALTH_COLUMNS
            ],
        }
        for region in ADMIN_REGION_KEYS
    ]

    task_health = [
        {"key": key, "label": label, **health[key]}
        for key, label in ADMIN_TASK_HEALTH_COLUMNS
    ]

    active_runs = []
    for ctx in RUN_REGISTRY.all_contexts():
        if ctx.get("status") not in ACTIVE_RUN_STATUSES:
            continue
        task = _task_by_id(ctx.get("task_id"))
        active_runs.append({
            "task_name": task["name"] if task else f"Task {ctx.get('task_id')}",
            "username": ctx.get("username") or "unknown",
            "status": ctx.get("status", "Running"),
        })
    active_runs.sort(key=lambda run: run["task_name"])

    recent_rows = TaskRun.objects.using("default").values(
        "id",
        "task__name",
        "triggered_by__username",
        "status",
        "completed_at",
    ).order_by("-started_at")[:8]
    recent_runs = [
        {
            "id": row["id"],
            "task": row.get("task__name") or "—",
            "user": row.get("triggered_by__username") or "—",
            "status": row["status"],
            "completed_at": _local_time(row["completed_at"], "%d %b %H:%M"),
        }
        for row in recent_rows
    ]

    role_rows = UserManagement.objects.using("default").filter(
        is_active=True
    ).values("role").annotate(total=Count("id")).order_by("role")
    users_by_role = [
        {"role": row["role"] or "Unassigned", "count": row["total"]}
        for row in role_rows
    ]

    return {
        "night": night.isoformat() if night else "",
        "total_crs": total_crs,
        "planned_crs": planned_crs,
        "regions": regions,
        "task_health": task_health,
        "locks": [
            {
                "region": region,
                "locked_by": info["locked_by"],
                "expires_at": _local_time(info["expires_at"], "%H:%M:%S"),
            }
            for region, info in sorted(lock_map.items())
        ],
        "active_runs": active_runs,
        "recent_runs": recent_runs,
        "users_by_role": users_by_role,
        "users": _admin_user_options(),
    }


@require_http_methods(["GET", "POST"])
def admin_dashboard_view(request):
    """Operations dashboard at /admin/ (Admin role and staff only).

    Anonymous visitors get a dedicated sign-in page at this URL, so /admin/
    can be opened directly; a successful login lands them back on /admin/.
    """
    if not request.user.is_authenticated:
        message = _login_reason_message(request)
        if request.method == "POST":
            form = LoginForm(request.POST)
            if form.is_valid():
                user = authenticate(
                    request,
                    username=form.cleaned_data["username"],
                    password=form.cleaned_data["password"],
                )
                if user is not None:
                    login(request, user)
                    logger.info(
                        "User %s logged in through /admin/", user.username
                    )
                    return redirect("admin_dashboard")
                message = "Invalid username or password"
                logger.warning(
                    "Failed /admin/ login attempt for %s",
                    form.cleaned_data["username"],
                )
        else:
            form = LoginForm()
        return render(
            request,
            "dashboard/login.html",
            {"form": form, "message": message, "admin_login": True},
        )

    if not (
        request.user.is_staff
        and access.role_at_least(access.user_role(request.user), access.ROLE_ADMIN)
    ):
        return redirect("home")
    ctx = _common_context(request)
    ctx["selected_option"] = "admin"
    ctx["admin_snapshot"] = _admin_dashboard_snapshot(request)
    return render(request, "dashboard/admin_dashboard.html", ctx)


@require_POST
@login_required(login_url="login")
@handle_exceptions
def acknowledge_alert(request, task_id):
    """Clear a blocking alert after the user pressed OK.

    The alert lives on the run runtime until acknowledged, so navigating away
    and back must not show the same dialog again.
    """
    run_key = (request.POST.get("run_key") or "").strip()
    runtime = RUN_REGISTRY.get(request.user.id, task_id, run_key)
    if runtime is None:
        return JsonResponse(
            {"ok": False, "message": "No active run found."}, status=404
        )
    runtime["alert_required"] = False
    runtime["alert_title"] = ""
    runtime["alert_text"] = ""
    return JsonResponse({"ok": True})


@require_GET
@login_required(login_url="login")
@module_access_json("admin_dashboard")
def admin_dashboard_data(request):
    """Live snapshot for the admin dashboard's 10-second polling."""
    if not request.user.is_staff:
        return JsonResponse(
            {"ok": False, "message": "Staff access required."}, status=403
        )
    return JsonResponse({"ok": True, "snapshot": _admin_dashboard_snapshot(request)})


@require_GET
@login_required(login_url="login")
@module_access_json("admin_dashboard")
def admin_user_logs(request):
    """Return the tail of one user's task log for the admin dashboard."""
    if not request.user.is_staff:
        return JsonResponse(
            {"ok": False, "message": "Staff access required."}, status=403
        )

    username = request.GET.get("username", "").strip()
    if not username:
        return JsonResponse(
            {"ok": False, "message": "Select a user first."}, status=400
        )

    try:
        limit = int(request.GET.get("limit", 200))
    except (TypeError, ValueError):
        limit = 200
    limit = min(max(limit, 1), 1000)

    lines, source = _read_user_log(username, limit)
    return JsonResponse({
        "ok": True,
        "username": username,
        "source": source,
        "lines": lines,
    })


# ────────────────────────────────────────────────────────────────
# View: Get the Employee List
# ────────────────────────────────────────────────────────────────
@require_GET
@login_required(login_url="login")
@module_access_json("region_crs")
def fetch_user_options(request):
    # User = UserManagement()
    users = list(
        UserManagement.objects.filter(is_active=True)
        .order_by("employee_name")
        .values("id", "employee_name")   # adjust fields to what you store/display
    )
    return JsonResponse({"ok": True, "users": users})


# ────────────────────────────────────────────────────────────────
# NIAM Credentials (self-service OLM ID / Password update)
# ────────────────────────────────────────────────────────────────
@login_required(login_url="login")
@module_access("niam_credentials")
def niam_credentials_view(request):
    """Render the NIAM Credentials page for the logged-in user."""
    ctx = _common_context(request)
    ctx["selected_option"] = "niam_credentials"
    ctx["niam_olm_id"] = getattr(request.user, "niam_olm_id", "") or ""
    ctx["niam_password_set"] = bool(getattr(request.user, "niam_password", ""))
    return render(request, "dashboard/niam_credentials.html", ctx)


@require_POST
@login_required(login_url="login")
@handle_exceptions
def update_niam_credentials(request):
    """
    Update the current user's NIAM OLM ID and NIAM Password.

    Accepts JSON body:
        {
            "niam_olm_id": "...",
            "niam_password": "...",
            "confirm_niam_password": "..."
        }
    Any logged-in user (including non-admin) may update only their own credentials.
    """
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        raise ValidationException("Invalid JSON payload.")

    if not isinstance(payload, dict):
        raise ValidationException("Request body must be a JSON object.")

    form = NiamCredentialsForm(data=payload)
    if not form.is_valid():
        errors = {
            field: [str(err) for err in errs]
            for field, errs in form.errors.items()
        }
        first_message = next(
            (msgs[0] for msgs in errors.values() if msgs),
            "Please correct the errors and try again.",
        )
        return JsonResponse(
            {
                "ok": False,
                "title": "Validation Error",
                "message": first_message,
                "errors": errors,
                "status_code": 400,
            },
            status=400,
        )

    user = request.user
    user.niam_olm_id = form.cleaned_data["niam_olm_id"]
    user.niam_password = form.cleaned_data["niam_password"]
    user.save(update_fields=["niam_olm_id", "niam_password"])

    logger.info(
        "User %s updated NIAM credentials (OLM ID: %s)",
        user.username,
        user.niam_olm_id,
    )
    return JsonResponse(
        {
            "ok": True,
            "message": "NIAM credentials updated successfully.",
            "niam_olm_id": user.niam_olm_id,
        }
    )


# ────────────────────────────────────────────────────────────────
# Change Password (self-service)
# ────────────────────────────────────────────────────────────────
@login_required(login_url="login")
@module_access("change_password")
def change_password_view(request):
    """Render the Change Password page for the logged-in user."""
    ctx = _common_context(request)
    ctx["selected_option"] = "change_password"
    return render(request, "dashboard/change_password.html", ctx)


@require_POST
@login_required(login_url="login")
@handle_exceptions
def update_password(request):
    """
    Change the current user's password after verifying the current one.

    Accepts JSON body:
        {
            "current_password": "...",
            "new_password": "...",
            "confirm_password": "..."
        }
    The session is kept alive after the password changes.
    """
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        raise ValidationException("Invalid JSON payload.")

    if not isinstance(payload, dict):
        raise ValidationException("Request body must be a JSON object.")

    form = ChangePasswordForm(data=payload, user=request.user)
    if not form.is_valid():
        errors = {
            field: [str(err) for err in errs]
            for field, errs in form.errors.items()
        }
        first_message = next(
            (msgs[0] for msgs in errors.values() if msgs),
            "Please correct the errors and try again.",
        )
        return JsonResponse(
            {
                "ok": False,
                "title": "Validation Error",
                "message": first_message,
                "errors": errors,
                "status_code": 400,
            },
            status=400,
        )

    user = request.user
    user.set_password(form.cleaned_data["new_password"])
    user.save(update_fields=["password"])
    # Keep this login valid: Django rotates the session auth hash on save.
    update_session_auth_hash(request, user)

    logger.info("User %s changed their password", user.username)
    return JsonResponse(
        {"ok": True, "message": "Password updated successfully."}
    )


VENDOR_ANALYSIS_FIELDS = [    "circle",
    "region",
    "cr_no",
    "activity_status",
    "vendor",
    "execution_type",
    "planning_status",
]

def _vendor_analysis_dates(date_str="", range_key=""):
    """
    Return (start_date, end_date, error_message).

    A user may choose:
      - one exact date: YYYY-MM-DD;
      - Last One Month: 30 calendar days including today;
      - Last Three Months: 90 calendar days including today;
      - Last Six Months: 180 calendar days including today.
    """
    date_str = (date_str or "").strip()
    range_key = (range_key or "").strip()

    if date_str:
        try:
            selected_date = datetime.strptime(
                date_str,
                "%Y-%m-%d",
            ).date()
        except ValueError:
            return None, None, "Invalid date format. Use YYYY-MM-DD."

        return selected_date, selected_date, None

    today = datetime.today().date()

    range_days = {
        "1m": 30,
        "3m": 90,
        "6m": 180,
    }

    if range_key not in range_days:
        return (
            None,
            None,
            "Select one date or choose Last One Month, "
            "Last Three Months, or Last Six Months.",
        )

    return (
        today - timedelta(days=range_days[range_key]),
        today,
        None,
    )

def _vendor_analysis_text(value, fallback="Not Mentioned"):
    """
    Normalize blank, null, pandas-like, and inconsistent text values.
    """
    if value is None:
        return fallback

    text = str(value).strip()

    if text.lower() in {
        "",
        "nan",
        "na",
        "n/a",
        "n.a",
        "n.a.",
        "none",
        "null",
        "nat",
        "<na>",
    }:
        return fallback

    return text

def _analysis_status_key(value):
    """
    Convert Activity Status variants into the three displayed buckets.
    """
    status = _vendor_analysis_text(
        value,
        fallback="",
    ).lower()

    if status == "completed":
        return "completed"

    if status in {
        "rollback",
        "rolled back",
        "rolled-back",
    }:
        return "rollback"

    if status in {
        "cancelled",
        "canceled",
        "cancel",
    }:
        return "cancelled"

    return "other"

def _analysis_execution_type_key(value):
    """
    Convert Execution Type variants into the three displayed buckets.
    """
    execution_type = _vendor_analysis_text(
        value,
        fallback="",
    ).lower()

    if execution_type in {
        "partial automation",
        "partial_automation",
        "partial-automation",
        "partialautomation",
    }:
        return "partial_automation"

    if execution_type == "automation":
        return "automation"

    if execution_type == "manual":
        return "manual"

    return "other"

def _vendor_analysis_vendor_bucket(value):
    """
    Normalize the vendor value.

    If the raw vendor text contains more than one vendor separated
    by "/" or ",", the row is grouped under a single "Combination"
    bucket. Otherwise the cleaned single vendor name is returned.
    """
    vendor_text = _vendor_analysis_text(value)

    # Split on "/" or "," (any surrounding spaces are ignored).
    parts = [
        part.strip()
        for part in re.split(r"[/,]", vendor_text)
        if part.strip()
    ]

    # More than one distinct vendor -> Combination bucket.
    if len(parts) > 1:
        return "Combination"

    # Single vendor (or fallback text) returned as-is.
    return parts[0] if parts else vendor_text

@login_required(login_url="login")
@module_access("vendor_wise_analysis")
def vendor_wise_analysis_view(request):
    """
    Render Vendor Wise Analysis page.
    """
    ctx = _common_context(request)
    ctx["selected_option"] = "vendor_wise_analysis"

    return render(
        request,
        "dashboard/vendor_wise_analysis.html",
        ctx,
    )

@require_GET
@login_required(login_url="login")
@module_access_json("vendor_wise_analysis")
def fetch_vendor_wise_analysis(request):
    """
    Return table and chart-ready Vendor Wise Analysis data.

    The summary grouping is:
        Circle + Vendor

    Only active master records are included, preventing historical
    Copy-on-Write versions from being counted.
    """
    date_str = request.GET.get("date", "")
    range_key = request.GET.get("range", "")

    start_date, end_date, error_message = _vendor_analysis_dates(
        date_str=date_str,
        range_key=range_key,
    )

    if error_message:
        return JsonResponse(
            {
                "ok": False,
                "message": error_message,
            },
            status=400,
        )

    # Requirement: query master_cr_database.
    #
    # If your project requires report reads to occur through replica,
    # change only "default" to "replica" below.
    raw_rows = list(
        MasterCRDatabase.objects
        .using("default")
        .filter(
            execution_date__isnull=False,
            execution_date__gte=start_date,
            execution_date__lte=end_date,
            is_active=True,
            planning_status__iexact="planned",
        )
        .values(*VENDOR_ANALYSIS_FIELDS)
        .order_by(
            "circle",
            "vendor",
            "cr_no",
        )
    )

    grouped = {}
    vendor_totals = {}
    heatmap = {}

    totals = {
        "total_cr": 0,
        "completed": 0,
        "rollback": 0,
        "cancelled": 0,
        "automation": 0,
        "partial_automation": 0,
        "manual": 0,
    }

    for raw_row in raw_rows:

        planning_status = _vendor_analysis_text(
                    raw_row.get("planning_status"),
                    fallback="",
                ).lower()

        if planning_status != "planned":
            continue

        circle = _vendor_analysis_text(
            raw_row.get("circle"),
        )
        vendor = _vendor_analysis_vendor_bucket(
            raw_row.get("vendor"),
        )
        region = _vendor_analysis_text(
            raw_row.get("region"),
        )

        activity_status_key = _analysis_status_key(
            raw_row.get("activity_status"),
        )
        execution_type_key = _analysis_execution_type_key(
            raw_row.get("execution_type"),
        )

        circle_vendor_key = (circle, vendor)

        if circle_vendor_key not in grouped:
            grouped[circle_vendor_key] = {
                "circle": circle,
                "vendor": vendor,
                "regions": set(),
                "total_count": 0,
                "completed": 0,
                "rollback": 0,
                "cancelled": 0,
                "automation": 0,
                "partial_automation": 0,
                "manual": 0,
            }

        summary = grouped[circle_vendor_key]
        summary["regions"].add(region)
        summary["total_count"] += 1

        totals["total_cr"] += 1

        if activity_status_key == "completed":
            summary["completed"] += 1
            totals["completed"] += 1

        elif activity_status_key == "rollback":
            summary["rollback"] += 1
            totals["rollback"] += 1

        elif activity_status_key == "cancelled":
            summary["cancelled"] += 1
            totals["cancelled"] += 1

        if execution_type_key == "automation":
            summary["automation"] += 1
            totals["automation"] += 1

        elif execution_type_key == "partial_automation":
            summary["partial_automation"] += 1
            totals["partial_automation"] += 1

        elif execution_type_key == "manual":
            summary["manual"] += 1
            totals["manual"] += 1

        if vendor not in vendor_totals:
            vendor_totals[vendor] = {
                "vendor": vendor,
                "total_count": 0,
                "completed": 0,
                "rollback": 0,
                "cancelled": 0,
                "automation": 0,
                "partial_automation": 0,
                "manual": 0,
            }

        vendor_summary = vendor_totals[vendor]
        vendor_summary["total_count"] += 1

        if activity_status_key == "completed":
            vendor_summary["completed"] += 1

        elif activity_status_key == "rollback":
            vendor_summary["rollback"] += 1

        elif activity_status_key == "cancelled":
            vendor_summary["cancelled"] += 1

        if execution_type_key == "automation":
            vendor_summary["automation"] += 1

        elif execution_type_key == "partial_automation":
            vendor_summary["partial_automation"] += 1

        elif execution_type_key == "manual":
            vendor_summary["manual"] += 1

        if vendor not in heatmap:
            heatmap[vendor] = {}

        if circle not in heatmap[vendor]:
            heatmap[vendor][circle] = {
                "total_count": 0,
                "completed": 0,
            }

        heatmap[vendor][circle]["total_count"] += 1

        if activity_status_key == "completed":
            heatmap[vendor][circle]["completed"] += 1

    summary_rows = []

    for value in grouped.values():
        summary_rows.append({
            "circle": value["circle"],
            "region": ", ".join(sorted(value["regions"])),
            "vendor": value["vendor"],
            "total_count": value["total_count"],
            "completed": value["completed"],
            "rollback": value["rollback"],
            "cancelled": value["cancelled"],
            "automation": value["automation"],
            "partial_automation": value["partial_automation"],
            "manual": value["manual"],
        })

    summary_rows.sort(
        key=lambda row: (
            row["circle"].lower(),
            row["vendor"].lower() == "combination",  # False sorts before True
            row["vendor"].lower(),
        )
    )

    vendor_rows = list(vendor_totals.values())
    vendor_rows.sort(
        key=lambda row: row["vendor"].lower()
    )

    circles = sorted({
        row["circle"]
        for row in summary_rows
    }, key=str.lower)

    vendors = sorted(
        {row["vendor"] for row in summary_rows},
        key=lambda v: (v.lower() == "combination", v.lower()),
    )

    heatmap_rows = []

    for vendor in vendors:
        values = []

        for circle in circles:
            counts = heatmap.get(vendor, {}).get(
                circle,
                {
                    "total_count": 0,
                    "completed": 0,
                },
            )

            total_count = counts["total_count"]
            completed_count = counts["completed"]

            completion_rate = (
                round((completed_count / total_count) * 100, 1)
                if total_count
                else None
            )

            values.append({
                "circle": circle,
                "total_count": total_count,
                "completed": completed_count,
                "completion_rate": completion_rate,
            })

        heatmap_rows.append({
            "vendor": vendor,
            "values": values,
        })

    total_cr = totals["total_cr"]

    completion_rate = (
        round((totals["completed"] / total_cr) * 100, 1)
        if total_cr
        else 0
    )

    automation_rate = (
        round((totals["automation"] / total_cr) * 100, 1)
        if total_cr
        else 0
    )

    if date_str:
        period_label = start_date.strftime("%d-%m-%Y")
    else:
        range_labels = {
            "1m": "Last One Month",
            "3m": "Last Three Months",
            "6m": "Last Six Months",
        }

        period_label = (
            f"{range_labels.get(range_key, 'Selected Period')} "
            f"({start_date.strftime('%d-%m-%Y')} to "
            f"{end_date.strftime('%d-%m-%Y')})"
        )

    return JsonResponse({
        "ok": True,
        "message": (
            f"Analysis generated for {total_cr} active planned CR(s), "
            f"with {len(summary_rows)} Circle/Vendor group(s)."
        ),
        "period_label": period_label,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),

        "kpis": {
            "total_cr": total_cr,
            "completed": totals["completed"],
            "rollback": totals["rollback"],
            "cancelled": totals["cancelled"],
            "completion_rate": completion_rate,
            "automation_rate": automation_rate,
        },

        "rows": summary_rows,

        "charts": {
            "vendor_status": vendor_rows,
            "vendor_execution_type": vendor_rows,
            "heatmap": {
                "circles": circles,
                "vendors": heatmap_rows,
            },
        },
    })


CR_SUCCESS_ANALYSIS_FIELDS = [
    "circle",
    "region",
    "cr_no",
    "activity_description",
    "activity_status",
    "planning_status",
]


@login_required(login_url="login")
@module_access("cr_success_rate_analysis")
def cr_success_rate_analysis_view(request):
    """
    Render the CR Success Rate Analysis page.
    """
    context = _common_context(request)
    context["selected_option"] = "cr_success_rate_analysis"

    return render(
        request,
        "dashboard/cr_success_rate_analysis.html",
        context,
    )


@require_GET
@login_required(login_url="login")
@module_access_json("cr_success_rate_analysis")
def fetch_cr_success_rate_analysis(request):
    """
    Build CR Success Rate analysis from active, planned MasterCRDatabase
    records for one selected execution date or one selected date range.

    Summary outputs:
    - Circle + Region status counts and total CR count.
    - Circle-only status counts for the Circle chart.
    - Region-only status counts and total CR count.
    - Overall KPI values and chart-ready status counts.
    """
    date_str = request.GET.get("date", "")
    range_key = request.GET.get("range", "")

    start_date, end_date, error_message = _vendor_analysis_dates(
        date_str=date_str,
        range_key=range_key,
    )

    if error_message:
        return JsonResponse(
            {
                "ok": False,
                "message": error_message,
            },
            status=400,
        )

    raw_rows = list(
        MasterCRDatabase.objects
        .using("default")
        .filter(
            execution_date__isnull=False,
            execution_date__gte=start_date,
            execution_date__lte=end_date,
            is_active=True,
            planning_status__iexact="planned",
        )
        .values(*CR_SUCCESS_ANALYSIS_FIELDS)
        .order_by(
            "region",
            "circle",
            "cr_no",
        )
    )

    circle_summary = {}
    circle_region_summary = {}
    region_summary = {}

    total_cr = 0
    total_completed = 0
    total_rollback = 0
    total_cancelled = 0

    for raw_row in raw_rows:
        planning_status = _vendor_analysis_text(
                    raw_row.get("planning_status"),
                    fallback="",
                ).lower()

        if planning_status != "planned":
            continue
        circle = _vendor_analysis_text(
            raw_row.get("circle"),
            fallback="Not Mentioned",
        )
        region = _vendor_analysis_text(
            raw_row.get("region"),
            fallback="Not Mentioned",
        )
        status_key = _analysis_status_key(
            raw_row.get("activity_status"),
        )

        total_cr += 1

        if circle not in circle_summary:
            circle_summary[circle] = {
                "circle": circle,
                "total_count": 0,
                "completed": 0,
                "rollback": 0,
                "cancelled": 0,
            }

        circle_region_key = (circle, region)

        if circle_region_key not in circle_region_summary:
            circle_region_summary[circle_region_key] = {
                "circle": circle,
                "region": region,
                "total_count": 0,
                "completed": 0,
                "rollback": 0,
                "cancelled": 0,
            }

        if region not in region_summary:
            region_summary[region] = {
                "region": region,
                "total_count": 0,
                "completed": 0,
                "rollback": 0,
                "cancelled": 0,
            }

        circle_row = circle_summary[circle]
        circle_region_row = circle_region_summary[circle_region_key]
        region_row = region_summary[region]

        circle_row["total_count"] += 1
        circle_region_row["total_count"] += 1
        region_row["total_count"] += 1

        if status_key == "completed":
            circle_row["completed"] += 1
            circle_region_row["completed"] += 1
            region_row["completed"] += 1
            total_completed += 1

        elif status_key == "rollback":
            circle_row["rollback"] += 1
            circle_region_row["rollback"] += 1
            region_row["rollback"] += 1
            total_rollback += 1

        elif status_key == "cancelled":
            circle_row["cancelled"] += 1
            circle_region_row["cancelled"] += 1
            region_row["cancelled"] += 1
            total_cancelled += 1

    circle_rows = list(circle_summary.values())
    circle_rows.sort(
        key=lambda row: row["circle"].lower()
    )

    circle_region_rows = list(circle_region_summary.values())
    circle_region_rows.sort(
        key=lambda row: (
            row["region"].lower(),
            row["circle"].lower(),
        )
    )

    region_rows = list(region_summary.values())
    region_rows.sort(
        key=lambda row: row["region"].lower()
    )

    completion_rate = (
        round((total_completed / total_cr) * 100, 1)
        if total_cr
        else 0
    )

    if date_str:
        period_label = start_date.strftime("%d-%m-%Y")
    else:
        range_labels = {
            "1m": "Last One Month",
            "3m": "Last Three Months",
            "6m": "Last Six Months",
        }
        period_label = (
            f"{range_labels.get(range_key, 'Selected Period')} "
            f"({start_date.strftime('%d-%m-%Y')} to "
            f"{end_date.strftime('%d-%m-%Y')})"
        )

    return JsonResponse({
        "ok": True,
        "message": (
            f"CR Success Rate Analysis generated for {total_cr} "
            f"active planned CR(s)."
        ),
        "period_label": period_label,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "kpis": {
            "total_cr": total_cr,
            "completed": total_completed,
            "completion_rate": completion_rate,
            "rollback": total_rollback,
            "cancelled": total_cancelled,
        },
        "circle_region_rows": circle_region_rows,
        "region_rows": region_rows,
        "charts": {
            "by_circle": circle_rows,
            "by_region": region_rows,
        },
    })

TEAM_PERFORMANCE_FIELDS = [
    "circle",
    "region",
    "cr_no",
    "activity_executor",
    "risk",
    "vendor",
    "execution_type",
    "activity_status",
]

def _team_risk_level(value):
    """
    Map MasterCRDatabase risk values into requested risk buckets.

    Level-1:
        1-Extensive/Widespread

    Level-2:
        2-Significant/Large

    Values outside these definitions are excluded from Level-1/Level-2
    counts but remain included in Total CRs.
    """
    risk_value = _vendor_analysis_text(
        value,
        fallback="",
    ).lower()

    if risk_value in {
        "1-extensive/widespread",
        "1 - extensive/widespread",
        "1-extensive / widespread",
        "1 - extensive / widespread",
        "level-1",
        "level 1",
        "l1",
    }:
        return "level_1"

    if risk_value in {
        "2-significant/large",
        "2 - significant/large",
        "2-significant / large",
        "2 - significant / large",
        "level-2",
        "level 2",
        "l2",
    }:
        return "level_2"

    return "other"

def _empty_team_status_summary():
    """
    Standard count structure for Circle/Region team summaries.
    """
    return {
        "total_count": 0,
        "level_1": 0,
        "level_2": 0,
        "completed": 0,
        "rollback": 0,
        "cancelled": 0,
    }

def _empty_team_execution_summary():
    """
    Standard count structure for Activity Executor + Execution Type summary.
    """
    return {
        "total_count": 0,
        "level_1": 0,
        "level_2": 0,
        "completed": 0,
        "automation": 0,
        "partial_automation": 0,
        "manual": 0,
    }


def _empty_team_vendor_summary():
    """
    Standard count structure for Activity Executor + Vendor summary.
    """
    return {
        "total_count": 0,
        "ericsson": 0,
        "nokia": 0,
        "cisco": 0,
        "huawei": 0,
        "combination": 0,
        "completed": 0,
        "rollback": 0,
        "cancelled": 0,
    }

@login_required(login_url="login")
@module_access("team_performance_analysis")
def team_performance_analysis_view(request):
    """
    Render Team Performance Analysis page.
    """
    context = _common_context(request)
    context["selected_option"] = "team_performance_analysis"

    return render(
        request,
        "dashboard/team_performance_analysis.html",
        context,
    )

@require_GET
@login_required(login_url="login")
@module_access_json("team_performance_analysis")
def fetch_team_performance_analysis(request):
    """
    Build Team Performance Analysis from active planned MasterCRDatabase
    records for one selected date or selected date range.

    Returned summaries:
    - Activity Executor consolidated summary.
    - Region + Activity Executor summary.
    - Activity Executor + Execution Type summary.
    - Activity Executor + Vendor summary.
    - Activity Executor × Circle completion-rate heatmap.
    - Activity Executor × Region completion-rate heatmap.
    """
    date_str = request.GET.get("date", "")
    range_key = request.GET.get("range", "")

    start_date, end_date, error_message = _vendor_analysis_dates(
        date_str=date_str,
        range_key=range_key,
    )

    if error_message:
        return JsonResponse(
            {
                "ok": False,
                "message": error_message,
            },
            status=400,
        )

    raw_rows = list(
        MasterCRDatabase.objects
        .using("default")
        .filter(
            execution_date__isnull=False,
            execution_date__gte=start_date,
            execution_date__lte=end_date,
            is_active=True,
            planning_status__iexact="planned",
        )
        .values(*TEAM_PERFORMANCE_FIELDS)
        .order_by(
            "activity_executor",
            "region",
            "circle",
            "cr_no",
        )
    )

    executor_summary = {}
    region_executor_summary = {}
    executor_execution_summary = {}
    executor_vendor_summary = {}
    executor_totals = {}

    executor_risk_heatmap = {}
    region_executor_heatmap = {}

    total_cr = 0
    total_completed = 0
    total_rollback = 0
    total_cancelled = 0
    total_automation = 0

    for raw_row in raw_rows:
        circle = _vendor_analysis_text(
            raw_row.get("circle"),
            fallback="Not Mentioned",
        )
        region = _vendor_analysis_text(
            raw_row.get("region"),
            fallback="Not Mentioned",
        )
        executor = _vendor_analysis_text(
            raw_row.get("activity_executor"),
            fallback="Not Mentioned",
        )

        risk_level = _team_risk_level(
            raw_row.get("risk"),
        )
        status_key = _analysis_status_key(
            raw_row.get("activity_status"),
        )
        execution_key = _analysis_execution_type_key(
            raw_row.get("execution_type"),
        )
        vendor_bucket = _vendor_analysis_vendor_bucket(
            raw_row.get("vendor"),
        )

        total_cr += 1

        # ------------------------------------------------------------
        # 1. Consolidated Activity Executor Summary
        # ------------------------------------------------------------
        if executor not in executor_summary:
            executor_summary[executor] = {
                "activity_executor": executor,
                "total_count": 0,
                "level_1": 0,
                "level_2": 0,
                "completed": 0,
                "rollback": 0,
                "cancelled": 0,
            }

        executor_summary_row = executor_summary[executor]
        executor_summary_row["total_count"] += 1

        # ------------------------------------------------------------
        # 2. Region + Activity Executor Summary
        # ------------------------------------------------------------
        region_executor_key = (region, executor)

        if region_executor_key not in region_executor_summary:
            region_executor_summary[region_executor_key] = {
                "region": region,
                "activity_executor": executor,
                **_empty_team_status_summary(),
            }

        region_executor_row = region_executor_summary[
            region_executor_key
        ]
        region_executor_row["total_count"] += 1

        # ------------------------------------------------------------
        # 3. Activity Executor + Execution Type Summary
        # ------------------------------------------------------------
        if executor not in executor_execution_summary:
            executor_execution_summary[executor] = {
                "activity_executor": executor,
                **_empty_team_execution_summary(),
            }

        executor_execution_row = executor_execution_summary[
            executor
        ]
        executor_execution_row["total_count"] += 1

        # ------------------------------------------------------------
        # 4. Activity Executor + Vendor Summary
        # ------------------------------------------------------------
        if executor not in executor_vendor_summary:
            executor_vendor_summary[executor] = {
                "activity_executor": executor,
                **_empty_team_vendor_summary(),
            }

        executor_vendor_row = executor_vendor_summary[
            executor
        ]
        executor_vendor_row["total_count"] += 1

        # ------------------------------------------------------------
        # 5. Executor totals for stacked status/execution charts
        # ------------------------------------------------------------
        if executor not in executor_totals:
            executor_totals[executor] = {
                "activity_executor": executor,
                "total_count": 0,
                "completed": 0,
                "rollback": 0,
                "cancelled": 0,
                "automation": 0,
                "partial_automation": 0,
                "manual": 0,
            }

        executor_total_row = executor_totals[executor]
        executor_total_row["total_count"] += 1

        # ------------------------------------------------------------
        # 6. Activity Executor × Risk heatmap aggregation.
        #
        # Rows: Level-1, Level-2
        # Columns: Activity Executor
        # Values: completion percentage
        # ------------------------------------------------------------
        if risk_level in {"level_1", "level_2"}:
            if risk_level not in executor_risk_heatmap:
                executor_risk_heatmap[risk_level] = {}

            if executor not in executor_risk_heatmap[risk_level]:
                executor_risk_heatmap[risk_level][executor] = {
                    "total_count": 0,
                    "completed": 0,
                }

            executor_risk_heatmap[risk_level][executor][
                "total_count"
            ] += 1

        # ------------------------------------------------------------
        # 7. Region × Activity Executor heatmap aggregation.
        #
        # Rows: Region
        # Columns: Activity Executor
        # Values: completion percentage
        # ------------------------------------------------------------
        if region not in region_executor_heatmap:
            region_executor_heatmap[region] = {}

        if executor not in region_executor_heatmap[region]:
            region_executor_heatmap[region][executor] = {
                "total_count": 0,
                "completed": 0,
            }

        region_executor_heatmap[region][executor][
            "total_count"
        ] += 1

        # ------------------------------------------------------------
        # Risk-level counts
        # ------------------------------------------------------------
        if risk_level == "level_1":
            executor_summary_row["level_1"] += 1
            region_executor_row["level_1"] += 1
            executor_execution_row["level_1"] += 1

        elif risk_level == "level_2":
            executor_summary_row["level_2"] += 1
            region_executor_row["level_2"] += 1
            executor_execution_row["level_2"] += 1

        # ------------------------------------------------------------
        # Activity-status counts
        # ------------------------------------------------------------
        if status_key == "completed":
            executor_summary_row["completed"] += 1
            region_executor_row["completed"] += 1
            executor_execution_row["completed"] += 1
            executor_vendor_row["completed"] += 1
            executor_total_row["completed"] += 1

            if risk_level in {"level_1", "level_2"}:
                executor_risk_heatmap[risk_level][executor][
                    "completed"
                ] += 1

            region_executor_heatmap[region][executor][
                "completed"
            ] += 1


            total_completed += 1

        elif status_key == "rollback":
            executor_summary_row["rollback"] += 1
            region_executor_row["rollback"] += 1
            executor_vendor_row["rollback"] += 1
            executor_total_row["rollback"] += 1
            total_rollback += 1

        elif status_key == "cancelled":
            executor_summary_row["cancelled"] += 1
            region_executor_row["cancelled"] += 1
            executor_vendor_row["cancelled"] += 1
            executor_total_row["cancelled"] += 1
            total_cancelled += 1

        # ------------------------------------------------------------
        # Execution-type counts
        # ------------------------------------------------------------
        if execution_key == "automation":
            executor_execution_row["automation"] += 1
            executor_total_row["automation"] += 1
            total_automation += 1

        elif execution_key == "partial_automation":
            executor_execution_row["partial_automation"] += 1
            executor_total_row["partial_automation"] += 1

        elif execution_key == "manual":
            executor_execution_row["manual"] += 1
            executor_total_row["manual"] += 1

        # ------------------------------------------------------------
        # Vendor-bucket counts
        # ------------------------------------------------------------

        vendor_bucket_key = vendor_bucket.strip().lower()

        if vendor_bucket_key == "ericsson":
            executor_vendor_row["ericsson"] += 1

        elif vendor_bucket_key == "nokia":
            executor_vendor_row["nokia"] += 1
        
        elif vendor_bucket_key == "cisco":
            executor_vendor_row["cisco"] += 1
        
        elif vendor_bucket_key == "huawei":
            executor_vendor_row["huawei"] += 1

        elif vendor_bucket == "combination":
            executor_vendor_row["combination"] += 1

    # ------------------------------------------------------------
    # Build sorted output tables
    # ------------------------------------------------------------
    executor_summary_rows = list(executor_summary.values())
    executor_summary_rows.sort(
        key=lambda row: row["activity_executor"].lower()
    )

    region_executor_rows = list(region_executor_summary.values())
    region_executor_rows.sort(
        key=lambda row: (
            row["region"].lower(),
            row["activity_executor"].lower(),
        )
    )

    executor_execution_rows = list(
        executor_execution_summary.values()
    )
    executor_execution_rows.sort(
        key=lambda row: row["activity_executor"].lower()
    )

    executor_vendor_rows = list(executor_vendor_summary.values())
    executor_vendor_rows.sort(
        key=lambda row: row["activity_executor"].lower()
    )

    executor_total_rows = list(executor_totals.values())
    executor_total_rows.sort(
        key=lambda row: row["activity_executor"].lower()
    )

    executor_labels = sorted(
        executor_summary.keys(),
        key=str.lower,
    )

    executor_labels = sorted(
        executor_summary.keys(),
        key=str.lower,
    )

    risk_labels = ["level_1", "level_2"]

    risk_label_map = {
        "level_1": "Level-1",
        "level_2": "Level-2",
    }

    region_labels = sorted(
        region_executor_heatmap.keys(),
        key=str.lower,
    )

    # ------------------------------------------------------------
    # Build Risk × Activity Executor heatmap:
    # rows = risk levels; columns = executors.
    # ------------------------------------------------------------
    risk_heatmap_rows = []

    for risk_key in risk_labels:
        values = []

        for executor in executor_labels:
            counts = executor_risk_heatmap.get(
                risk_key,
                {},
            ).get(
                executor,
                {
                    "total_count": 0,
                    "completed": 0,
                },
            )

            total_count = counts["total_count"]
            completed = counts["completed"]

            completion_rate = (
                round((completed / total_count) * 100, 1)
                if total_count
                else None
            )

            values.append({
                "activity_executor": executor,
                "total_count": total_count,
                "completed": completed,
                "completion_rate": completion_rate,
            })

        risk_heatmap_rows.append({
            "risk_key": risk_key,
            "risk_label": risk_label_map[risk_key],
            "values": values,
        })

    # ------------------------------------------------------------
    # Build Region × Activity Executor heatmap:
    # rows = regions; columns = executors.
    # ------------------------------------------------------------
    region_executor_heatmap_rows = []

    for region in region_labels:
        values = []

        for executor in executor_labels:
            counts = region_executor_heatmap.get(
                region,
                {},
            ).get(
                executor,
                {
                    "total_count": 0,
                    "completed": 0,
                },
            )

            total_count = counts["total_count"]
            completed = counts["completed"]

            completion_rate = (
                round((completed / total_count) * 100, 1)
                if total_count
                else None
            )

            values.append({
                "activity_executor": executor,
                "total_count": total_count,
                "completed": completed,
                "completion_rate": completion_rate,
            })

        region_executor_heatmap_rows.append({
            "region": region,
            "values": values,
        })

    completion_rate = (
        round((total_completed / total_cr) * 100, 1)
        if total_cr
        else 0
    )

    automation_rate = (
        round((total_automation / total_cr) * 100, 1)
        if total_cr
        else 0
    )

    if date_str:
        period_label = start_date.strftime("%d-%m-%Y")
    else:
        range_labels = {
            "1m": "Last One Month",
            "3m": "Last Three Months",
            "6m": "Last Six Months",
        }

        period_label = (
            f"{range_labels.get(range_key, 'Selected Period')} "
            f"({start_date.strftime('%d-%m-%Y')} to "
            f"{end_date.strftime('%d-%m-%Y')})"
        )

    return JsonResponse({
        "ok": True,
        "message": (
            f"Team Performance Analysis generated for {total_cr} "
            f"active planned CR(s)."
        ),
        "period_label": period_label,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),

        "kpis": {
            "total_cr": total_cr,
            "completed": total_completed,
            "completion_rate": completion_rate,
            "automation_rate": automation_rate,
            "rollback": total_rollback,
            "cancelled": total_cancelled,
        },

        "executor_summary_rows": executor_summary_rows,
        "region_executor_rows": region_executor_rows,
        "executor_execution_rows": executor_execution_rows,
        "executor_vendor_rows": executor_vendor_rows,

        "charts": {
            "executor_status": executor_total_rows,

            # Use execution-specific rows. This guarantees all executors,
            # including those without a completed/rollback/cancelled record,
            # are represented with their execution-type counters.
            "executor_execution": executor_total_rows,

            "risk_executor_heatmap": {
                "executors": executor_labels,
                "risks": risk_heatmap_rows,
            },

            "region_executor_heatmap": {
                "executors": executor_labels,
                "regions": region_executor_heatmap_rows,
            },
        },
    })


AUTOMATION_CR_FIELDS = [
    "region",
    "cr_no",
    "bpms_cr_yes_no",
    "activity_type",
    "vendor",
    "execution_type",
    "activity_status",
    "planning_status",
]


def _automation_bpms_key(value):
    """Normalize BPMS CR Yes/No text into 'yes' / 'no' / 'other'."""
    bpms = _vendor_analysis_text(value, fallback="").lower()

    if bpms in {"yes", "y", "true", "1"}:
        return "bpms"

    if bpms in {"no", "n", "false", "0"}:
        return "non_bpms"

    return "other"

def _automation_activity_identity(value):
    """
    Create a normalized identity for Activity Type grouping.

    Handles differences in:
    - letter case
    - leading/trailing spaces
    - multiple spaces between words
    """
    text = _vendor_analysis_text(
        value,
        fallback="Not Mentioned",
    )

    return re.sub(r"\s+", " ", text).strip().lower()


@login_required(login_url="login")
@module_access("automation_cr_analysis")
def automation_cr_analysis_view(request):
    """Render Automation CR Analysis page."""
    ctx = _common_context(request)
    ctx["selected_option"] = "automation_cr_analysis"

    return render(
        request,
        "dashboard/automation_cr_analysis.html",
        ctx,
    )



@require_GET
@login_required(login_url="login")
@module_access_json("automation_cr_analysis")
def fetch_automation_cr_analysis(request):
    """
    Return chart-ready Automation CR Analysis data.

    Filters:
        - One selected execution date or a date range.
        - planning_status = planned.
        - activity_status = completed.
        - is_active = True.

    Summary:
        - One unique row per Activity Type.
        - Duplicate Activity Type records are merged.
        - Counts are aggregated for BPMS, Non-BPMS, Automation,
          Partial Automation and Manual.

    Charts:
        - Vendor Execution Type chart.
        - Vendor versus Region Automation Rate heatmap.
        - Activity Type versus Execution Type Automation Rate heatmap.
    """
    date_str = request.GET.get("date", "").strip()
    range_key = request.GET.get("range", "").strip()

    start_date, end_date, error_message = _vendor_analysis_dates(
        date_str=date_str,
        range_key=range_key,
    )

    if error_message:
        return JsonResponse(
            {
                "ok": False,
                "message": error_message,
            },
            status=400,
        )

    raw_rows = list(
        MasterCRDatabase.objects
        .using("default")
        .filter(
            execution_date__isnull=False,
            execution_date__gte=start_date,
            execution_date__lte=end_date,
            is_active=True,
            planning_status__iexact="planned",
            activity_status__iexact="completed",
        )
        .values(*AUTOMATION_CR_FIELDS)
        .order_by(
            "region",
            "activity_type",
            "vendor",
            "cr_no",
        )
    )

    activity_summary = {}
    vendor_totals = {}
    vendor_region_heatmap = {}
    activity_execution_heatmap = {}

    totals = {
        "total_cr": 0,
        "bpms": 0,
        "non_bpms": 0,
        "automation": 0,
        "partial_automation": 0,
        "manual": 0,
    }

    for raw_row in raw_rows:
        # Defensive validation even though the queryset already filters
        # these values.
        planning_status = _vendor_analysis_text(
            raw_row.get("planning_status"),
            fallback="",
        ).lower()

        activity_status = _vendor_analysis_text(
            raw_row.get("activity_status"),
            fallback="",
        ).lower()

        if planning_status != "planned":
            continue

        if activity_status != "completed":
            continue

        # Display value and normalized grouping key.
        activity_type_label = _vendor_analysis_text(
            raw_row.get("activity_type"),
            fallback="Not Mentioned",
        )

        activity_type_key = _automation_activity_identity(
            activity_type_label
        )

        region = _vendor_analysis_text(
            raw_row.get("region"),
            fallback="Not Mentioned",
        )

        vendor = _vendor_analysis_vendor_bucket(
            raw_row.get("vendor")
        )

        bpms_key = _automation_bpms_key(
            raw_row.get("bpms_cr_yes_no")
        )

        execution_type_key = _analysis_execution_type_key(
            raw_row.get("execution_type")
        )

        # ------------------------------------------------------------
        # 1. Activity Type summary
        #
        # One row is created for each normalized Activity Type.
        # Duplicate Activity Type rows are merged here.
        # ------------------------------------------------------------
        if activity_type_key not in activity_summary:
            activity_summary[activity_type_key] = {
                "activity_type": activity_type_label,
                "total_count": 0,
                "bpms": 0,
                "non_bpms": 0,
                "automation": 0,
                "partial_automation": 0,
                "manual": 0,
            }

        activity_summary_row = activity_summary[activity_type_key]

        activity_summary_row["total_count"] += 1
        totals["total_cr"] += 1

        if bpms_key == "bpms":
            activity_summary_row["bpms"] += 1
            totals["bpms"] += 1

        elif bpms_key == "non_bpms":
            activity_summary_row["non_bpms"] += 1
            totals["non_bpms"] += 1

        if execution_type_key == "automation":
            activity_summary_row["automation"] += 1
            totals["automation"] += 1

        elif execution_type_key == "partial_automation":
            activity_summary_row["partial_automation"] += 1
            totals["partial_automation"] += 1

        elif execution_type_key == "manual":
            activity_summary_row["manual"] += 1
            totals["manual"] += 1

        # ------------------------------------------------------------
        # 2. Vendor execution-type chart
        # ------------------------------------------------------------
        if vendor not in vendor_totals:
            vendor_totals[vendor] = {
                "vendor": vendor,
                "total_count": 0,
                "automation": 0,
                "partial_automation": 0,
                "manual": 0,
            }

        vendor_summary = vendor_totals[vendor]
        vendor_summary["total_count"] += 1

        if execution_type_key == "automation":
            vendor_summary["automation"] += 1

        elif execution_type_key == "partial_automation":
            vendor_summary["partial_automation"] += 1

        elif execution_type_key == "manual":
            vendor_summary["manual"] += 1

        # ------------------------------------------------------------
        # 3. Vendor versus Region automation heatmap
        # ------------------------------------------------------------
        if vendor not in vendor_region_heatmap:
            vendor_region_heatmap[vendor] = {}

        if region not in vendor_region_heatmap[vendor]:
            vendor_region_heatmap[vendor][region] = {
                "total_count": 0,
                "automation": 0,
            }

        vendor_region_cell = vendor_region_heatmap[vendor][region]
        vendor_region_cell["total_count"] += 1

        if execution_type_key == "automation":
            vendor_region_cell["automation"] += 1

        # ------------------------------------------------------------
        # 4. Activity Type versus Execution Type heatmap
        # ------------------------------------------------------------
        if activity_type_key not in activity_execution_heatmap:
            activity_execution_heatmap[activity_type_key] = {
                "activity_type": activity_type_label,
                "total_count": 0,
                "automation": 0,
                "partial_automation": 0,
                "manual": 0,
            }

        activity_heatmap_summary = (
            activity_execution_heatmap[activity_type_key]
        )

        activity_heatmap_summary["total_count"] += 1

        if execution_type_key in {
            "automation",
            "partial_automation",
            "manual",
        }:
            activity_heatmap_summary[execution_type_key] += 1

    # ------------------------------------------------------------
    # Activity Type summary rows
    # ------------------------------------------------------------
    summary_rows = list(activity_summary.values())

    summary_rows.sort(
        key=lambda row: row["activity_type"].lower()
    )

    # ------------------------------------------------------------
    # Vendor execution-type chart rows
    # ------------------------------------------------------------
    vendor_rows = list(vendor_totals.values())

    vendor_rows.sort(
        key=lambda row: (
            row["vendor"].lower() == "combination",
            row["vendor"].lower(),
        )
    )

    # ------------------------------------------------------------
    # Vendor versus Region heatmap
    # ------------------------------------------------------------
    regions = sorted(
        {
            region_name
            for vendor_data in vendor_region_heatmap.values()
            for region_name in vendor_data.keys()
        },
        key=str.lower,
    )

    vendors = sorted(
        vendor_region_heatmap.keys(),
        key=lambda value: (
            value.lower() == "combination",
            value.lower(),
        ),
    )

    vendor_region_heatmap_rows = []

    for vendor_name in vendors:
        values = []

        for region_name in regions:
            counts = vendor_region_heatmap.get(
                vendor_name,
                {},
            ).get(
                region_name,
                {
                    "total_count": 0,
                    "automation": 0,
                },
            )

            total_count = counts["total_count"]
            automation_count = counts["automation"]

            automation_rate = (
                round(
                    (automation_count / total_count) * 100,
                    1,
                )
                if total_count
                else None
            )

            values.append({
                "region": region_name,
                "total_count": total_count,
                "automation": automation_count,
                "automation_rate": automation_rate,
            })

        vendor_region_heatmap_rows.append({
            "vendor": vendor_name,
            "values": values,
        })

    # ------------------------------------------------------------
    # Activity Type versus Execution Type heatmap
    # ------------------------------------------------------------
    execution_labels = [
        "automation",
        "partial_automation",
        "manual",
    ]

    execution_label_map = {
        "automation": "Automation",
        "partial_automation": "Partial Automation",
        "manual": "Manual",
    }

    activity_execution_heatmap_rows = []

    sorted_activity_keys = sorted(
        activity_execution_heatmap.keys(),
        key=lambda activity_key: (
            activity_execution_heatmap[activity_key][
                "activity_type"
            ].lower()
        ),
    )

    for activity_type_key in sorted_activity_keys:
        activity_counts = activity_execution_heatmap[
            activity_type_key
        ]

        total_count = activity_counts["total_count"]
        values = []

        for execution_key in execution_labels:
            execution_count = activity_counts[execution_key]

            execution_rate = (
                round(
                    (execution_count / total_count) * 100,
                    1,
                )
                if total_count
                else None
            )

            values.append({
                "execution_type": execution_key,
                "execution_label": execution_label_map[
                    execution_key
                ],
                "count": execution_count,
                "total_count": total_count,
                "execution_rate": execution_rate,
            })

        activity_execution_heatmap_rows.append({
            "activity_type": activity_counts["activity_type"],
            "values": values,
        })

    # ------------------------------------------------------------
    # KPI calculations
    # ------------------------------------------------------------
    total_cr = totals["total_cr"]

    automation_rate = (
        round(
            (totals["automation"] / total_cr) * 100,
            1,
        )
        if total_cr
        else 0
    )

    partial_automation_rate = (
        round(
            (totals["partial_automation"] / total_cr) * 100,
            1,
        )
        if total_cr
        else 0
    )

    manual_rate = (
        round(
            (totals["manual"] / total_cr) * 100,
            1,
        )
        if total_cr
        else 0
    )

    if date_str:
        period_label = start_date.strftime("%d-%m-%Y")

    else:
        range_labels = {
            "1m": "Last One Month",
            "3m": "Last Three Months",
            "6m": "Last Six Months",
        }

        period_label = (
            f"{range_labels.get(range_key, 'Selected Period')} "
            f"({start_date.strftime('%d-%m-%Y')} to "
            f"{end_date.strftime('%d-%m-%Y')})"
        )

    return JsonResponse({
        "ok": True,
        "message": (
            f"Automation analysis generated for {total_cr} "
            f"active planned and completed CR(s), with "
            f"{len(summary_rows)} unique Activity Type group(s)."
        ),
        "period_label": period_label,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),

        "kpis": {
            "total_cr": total_cr,
            "bpms": totals["bpms"],
            "non_bpms": totals["non_bpms"],
            "automation": totals["automation"],
            "partial_automation": totals[
                "partial_automation"
            ],
            "manual": totals["manual"],
            "automation_rate": automation_rate,
        },

        "rows": summary_rows,

        "charts": {
            "vendor_execution_type": vendor_rows,

            "heatmap": {
                "regions": regions,
                "vendors": vendor_region_heatmap_rows,
            },

            "activity_execution_heatmap": {
                "execution_types": [
                    {
                        "key": "automation",
                        "label": "Automation",
                    },
                    {
                        "key": "partial_automation",
                        "label": "Partial Automation",
                    },
                    {
                        "key": "manual",
                        "label": "Manual",
                    },
                ],
                "activities": activity_execution_heatmap_rows,
            },
        },
    })


def _parse_niam_date_range(date_str):
    """Parse a single date (YYYY-MM-DD) into (from_dt, to_dt) covering that day."""
    if not date_str:
        raise ValueError("date is required")
    try:
        selected = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        selected = parser.parse(date_str)
        if hasattr(selected, "date"):
            selected = datetime.combine(selected.date(), datetime.min.time())
    from_dt = datetime.combine(selected.date(), datetime.min.time())
    to_dt = datetime.combine(selected.date(), datetime.max.time())
    return from_dt, to_dt


# NIAM Template Database period shortcuts: "past 1 week / 1 month / 1 year".
# The day counts are inclusive of today (e.g. 6 -> a 7-day window).
NIAM_RANGE_DAYS = {"1w": 6, "1m": 29, "1y": 364}
NIAM_RANGE_LABELS = {
    "1w": "Past 1 Week",
    "1m": "Past 1 Month",
    "1y": "Past 1 Year",
}


def _niam_period_bounds(date_str=None, range_key=None):
    """
    Resolve a fetch period from either an explicit date or a range shortcut.

    Returns (from_dt, to_dt, label, range_key). Exactly one of date_str / range_key
    must resolve; range_key takes precedence when both are supplied.
    """
    key = (range_key or "").strip().lower()
    if key in NIAM_RANGE_DAYS:
        today = timezone.localdate()
        start = today - timedelta(days=NIAM_RANGE_DAYS[key])
        from_dt = datetime.combine(start, datetime.min.time())
        to_dt = datetime.combine(today, datetime.max.time())
        used_range = key
    else:
        from_dt, to_dt = _parse_niam_date_range(date_str)
        used_range = ""

    # Only the calendar dates of the bounds are used (the rows are matched on
    # the CR start date-time's own date), so the bounds stay naive. No
    # timezone-aware values are built or compared anywhere on this page.
    if used_range:
        return from_dt, to_dt, NIAM_RANGE_LABELS[used_range], used_range
    return from_dt, to_dt, f"Night of {from_dt.strftime('%d-%m-%Y')}", ""


def _niam_table_order(obj):
    """Table order: newest night first, then SL. No (1 at the top), then id."""
    night = obj.execution_date or datetime.min.date()
    sno = obj.sno if obj.sno is not None else float("inf")
    return (-night.toordinal(), sno, obj.pk)


def _niam_naive_local(value):
    """
    Render a stored NIAM datetime as a naive Asia/Kolkata wall-clock string.

    The page and the RITM workbook show the same wall-clock values, e.g.
    "2026-11-05 00:00:00". Timezone information exists only inside the
    database: it is never surfaced to the page (no offsets, no "Z" suffix),
    which also keeps pandas/openpyxl from rejecting the values.
    """
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        return value
    try:
        parsed = timezone.localtime(value) if timezone.is_aware(value) else value
    except (ValueError, TypeError, OverflowError):
        return str(value)
    return parsed.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _niam_period_query(from_dt, to_dt, limit):
    """
    NIAM rows for the night(s) starting on the selected date(s).

    The page's date picker uses the same convention as "Fetch CR" and the
    "NIAM Ticket Generator": the selected date is the *night* date, and the
    CRs execute on the following day. A row generated for night D therefore
    carries ``execution_date`` and ``sr_cr_start_date_time`` on D + 1.

    Matching D + 1 is what makes the rows that were just fetched appear
    immediately, while still showing every row for exactly one selected night
    (no neighbouring-night duplicates). Rows without a CR start datetime fall
    back to their execution_date.
    """
    from .models import NIAMTicketGenerationTable

    from_date = from_dt.date() if hasattr(from_dt, 'date') else from_dt
    to_date = to_dt.date() if hasattr(to_dt, 'date') else to_dt
    exec_from = from_date + timedelta(days=1)
    exec_to = to_date + timedelta(days=1)

    return (
        NIAMTicketGenerationTable.objects.using("default")
        .filter(
            Q(sr_cr_start_date_time__date__range=(exec_from, exec_to))
            | Q(
                sr_cr_start_date_time__isnull=True,
                execution_date__range=(exec_from, exec_to),
            )
        )
        .order_by("-id")[:limit]
    )


# Fields hidden from the NIAM Template Database UI/export. ``execution_date`` is
# the internal upsert/filter key and is not one of the 24 displayed columns.
NIAM_TEMPLATE_EXCLUDED_FIELDS = ("id", "execution_date")


def _niam_template_columns():
    """
    Build the NIAM Template Database column skeleton.

    The display order and labels come from NIAM_COLUMN_TO_FIELD_MAPPING (the
    canonical 24 RITM_INPUT columns), and each column is flagged ``editable``
    when it is one of NIAM_EDITABLE_FIELDS. Used for the page-load skeleton and
    for fetch responses.
    """
    from .models import NIAMTicketGenerationTable
    from dashboard.task_modules.dependencies.extra_dependencies import (
        NIAM_COLUMN_TO_FIELD_MAPPING,
        NIAM_EDITABLE_FIELDS,
    )

    valid_fields = {
        field.name
        for field in NIAMTicketGenerationTable._meta.get_fields()
        if getattr(field, "concrete", False)
    }

    columns = []
    for label, field_name in NIAM_COLUMN_TO_FIELD_MAPPING.items():
        if field_name not in valid_fields:
            continue
        columns.append({
            "name": field_name,
            "label": label,
            "editable": field_name in NIAM_EDITABLE_FIELDS,
        })
    return columns


def _niam_dropdown_config():
    """Editable-column metadata + allowed options for the page dropdowns."""
    from dashboard.task_modules.dependencies.extra_dependencies import (
        NIAM_EDITABLE_FIELDS,
        NIAM_FIELD_TO_COLUMN,
        niam_dropdown_options,
    )

    options = niam_dropdown_options()
    editable = []
    for field_name in NIAM_EDITABLE_FIELDS:
        editable.append({
            "name": field_name,
            "label": NIAM_FIELD_TO_COLUMN.get(field_name, field_name),
        })
    return {"editable_columns": editable, "options": options}


@login_required(login_url="login")
@module_access("niam_template_db")
def niam_template_db_view(request):
    ctx = _common_context(request)
    ctx["selected_option"] = "niam_template_db"
    ctx["niam_columns"] = _niam_template_columns()
    ctx["niam_editable_config"] = _niam_dropdown_config()
    # Same roles as Region CRs may edit / save the NIAM template.
    from .Region_CRs.views import _user_can_edit_region_crs

    ctx["can_edit_niam"] = _user_can_edit_region_crs(request.user)
    return render(request, "dashboard/niam_template_db.html", ctx)


@require_GET
@login_required(login_url="login")
@module_access_json("niam_template_db")
def fetch_niam_template_data(request):
    from django.forms.models import model_to_dict
    from dashboard.task_modules.dependencies.extra_dependencies import (
        NIAM_DATETIME_FIELDS,
    )

    try:
        date_str = request.GET.get("date")
        range_key = request.GET.get("range")

        if not date_str and not range_key:
            return JsonResponse(
                {"ok": False, "message": "date or range is required"}, status=400
            )

        try:
            from_dt, to_dt, label, used_range = _niam_period_bounds(date_str, range_key)
        except ValueError:
            return JsonResponse(
                {"ok": False, "message": "Invalid date. Use YYYY-MM-DD."}, status=400
            )

        qs = _niam_period_query(from_dt, to_dt, limit=1000)

        columns_meta = _niam_template_columns()
        columns = [c["name"] for c in columns_meta]

        locks = _region_lock_map(request.user)
        rows = []
        for obj in sorted(qs, key=_niam_table_order):
            d = model_to_dict(obj)
            row = {"id": obj.pk}
            row.update({name: d.get(name) for name in columns})
            # NIAM rows have no DB region column: derive it from node details
            # (with the CR's region as a fallback) and mark only rows in the
            # user's persisted selection as editable. A selected region is still
            # read-only while another user holds its temporary lock.
            row_region = region_for_niam_row(obj)
            lock_info = locks.get(row_region) or {}
            locked_by_other = bool(lock_info.get("locked")) and not lock_info.get("mine")
            row["region"] = row_region
            row["editable"] = (
                region_is_selected(request, row_region) and not locked_by_other
            )
            row["locked_by"] = lock_info.get("by", "") if locked_by_other else ""
            # Datetime columns are returned as naive IST wall-clock strings —
            # the same values the RITM workbook holds, without any timezone.
            for field in NIAM_DATETIME_FIELDS:
                if field in row:
                    row[field] = _niam_naive_local(row[field])
            rows.append(row)

        from .Region_CRs.views import _user_can_edit_region_crs

        return JsonResponse({
            "ok": True,
            "columns": columns,
            "column_labels": {c["name"]: c["label"] for c in columns_meta},
            "editable_columns": [
                c["name"] for c in columns_meta if c.get("editable")
            ],
            "options": _niam_dropdown_config()["options"],
            "can_edit": _user_can_edit_region_crs(request.user),
            "selected_regions": get_selected_regions(request),
            "locks": locks,
            "rows": rows,
            "count": len(rows),
            "range": used_range,
            "period_label": label,
            "from_date": from_dt.date().isoformat(),
            "to_date": to_dt.date().isoformat(),
        })
    except Exception as e:
        logger.error("Error fetching NIAM template data: %s", e, exc_info=True)
        return JsonResponse({"ok": False, "message": str(e)}, status=500)


@require_GET
@login_required(login_url="login")
@module_access_json("niam_template_db")
def download_niam_template(request):
    from django.forms.models import model_to_dict
    import io
    from dashboard.task_modules.dependencies.extra_dependencies import NIAM_DATETIME_FIELDS

    try:
        date_str = request.GET.get("date")
        range_key = request.GET.get("range")

        if not date_str and not range_key:
            return JsonResponse(
                {"ok": False, "message": "date or range is required"}, status=400
            )

        try:
            from_dt, to_dt, label, used_range = _niam_period_bounds(date_str, range_key)
        except ValueError:
            return JsonResponse(
                {"ok": False, "message": "Invalid date. Use YYYY-MM-DD."}, status=400
            )

        qs = _niam_period_query(from_dt, to_dt, limit=5000)
        rows = [model_to_dict(o) for o in sorted(qs, key=_niam_table_order)]
        if not rows:
            return JsonResponse(
                {"ok": False, "message": "No data found for the selected period"},
                status=404,
            )

        columns_meta = _niam_template_columns()
        columns = [c["name"] for c in columns_meta]
        df = pd.DataFrame([{name: row.get(name) for name in columns} for row in rows])
        # Excel cannot store timezone-aware datetimes. Write the app-local
        # wall-clock time (Asia/Kolkata), as the RITM workbook does.
        for field in NIAM_DATETIME_FIELDS:
            if field in df.columns:
                series = pd.to_datetime(df[field], errors="coerce")
                if getattr(series.dt, "tz", None) is not None:
                    series = series.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
                df[field] = series
        from dashboard.utils.niam_excel_formatting import (
            style_niam_template_sheet,
        )

        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="NIAM_Template")
            style_niam_template_sheet(writer.sheets["NIAM_Template"], df)
        output.seek(0)

        if used_range:
            stamp = f"{from_dt.date().isoformat()}_{to_dt.date().isoformat()}"
            sheet_name = f"NIAM_Template_{label.replace(' ', '')}_{stamp}.xlsx"
        else:
            sheet_name = f"NIAM_Template_{from_dt.date().isoformat()}.xlsx"

        response = FileResponse(
            output,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="{sheet_name}"'
        return response
    except Exception as e:
        logger.error("Error downloading NIAM template: %s", e, exc_info=True)
        return JsonResponse({"ok": False, "message": str(e)}, status=500)


@require_POST
@login_required(login_url="login")
@module_access_json("niam_template_db")
@handle_exceptions
def start_niam_ticket_generation(request):
    """
    Raise the real NIAM tickets (task 9) from the NIAM Template Database page
    for the selected *night*.

    The page has already fetched/saved the NIAM rows, so this only needs to
    raise the tickets for them. Reuses the generic start_task flow so every
    user gets an isolated run, private logs and their own downloadable RITM
    Output workbook.
    """
    date_str = (request.POST.get("date") or "").strip()
    if not date_str:
        raise ValidationException(
            "Please select a Date before generating the NIAM ticket.",
            title="Missing Date",
        )
    try:
        night_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise ValidationException(
            "Invalid date format. Use YYYY-MM-DD.",
            title="Invalid Date Format",
        )

    # There must be NIAM rows for this night (executed the next day). Otherwise
    # the Playwright run would log in and then find nothing to raise.
    from .models import NIAMTicketGenerationTable

    has_rows = (
        NIAMTicketGenerationTable.objects.using("default")
        .filter(
            Q(niam_access_start_date_time__date=night_date)
            | Q(execution_date=night_date + timedelta(days=1))
        )
        .exists()
    )
    if not has_rows:
        raise NotFoundException(
            (
                f"No NIAM rows found for the night of {night_date}. "
                "Fetch the CRs and complete the template first, then try again."
            ),
            title="No Data",
        )

    # Delegate to the shared, per-user task starter (task 9 -> run_task).
    return start_task(request, RAISE_NIAM_TICKET_TASK_ID)


@require_POST
@login_required(login_url="login")
@module_access_json("niam_template_db")
@handle_exceptions
def start_niam_fetch_crs(request):
    """
    Trigger the "Fetch CRs" flow (task 8) from the NIAM Template Database page.

    Delegates to the shared per-user task runner, which imports
    ``dashboard.task_modules.niam_ticket_generation.tasks`` and calls its
    ``run_task`` with task id 8: validate/rebuild the selected night's
    SelectedDateTable, then build the NIAM input workbook so the page can show
    the Input sheet straight away.
    """
    date_str = (request.POST.get("date") or "").strip()
    if not date_str:
        raise ValidationException(
            "Please select a Date before fetching CRs.",
            title="Missing Date",
        )
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise ValidationException(
            "Invalid date format. Use YYYY-MM-DD.",
            title="Invalid Date Format",
        )

    # Delegate to the shared, per-user task starter (task 8 -> run_task).
    return start_task(request, FETCH_CRS_TASK_ID)


def _niam_workbook_for_region(night, region_name):
    """Resolve a region's RITM Input workbook, copying a sibling if needed.

    Fetch writes the workbook into the primary region folder (older runs only
    there), while Save Changes resolves it per row region. The workbook holds
    every NIAM row for the night, so any sibling copy is identical and safe to
    reuse instead of reporting "Workbook not found".
    """
    target = niam_template_path_for(night, region=region_name)
    if Path(target).exists():
        return target
    for candidate_region in (*region_paths.REGION_KEYS, region_paths.DEFAULT_REGION):
        if candidate_region == region_name:
            continue
        candidate = niam_template_path_for(night, region=candidate_region)
        if Path(candidate).exists():
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(candidate, target)
            logger.info("NIAM workbook %s copied from %s", target, candidate)
            return target
    return target


def _write_niam_edits_to_workbook(workbook_path, updates):
    """
    Write edited values into the RITM_INPUT sheet of a generated workbook.

    ``updates`` maps (sr_or_change_number_key, access_type_key) -> {field: value}.
    Rows are matched on (SR OR CHANGE NO, Access Type). Returns
    (rows_updated, warning_or_None); never raises.
    """
    from openpyxl import load_workbook

    from dashboard.task_modules.dependencies.extra_dependencies import (
        NIAM_EDITABLE_FIELDS,
        NIAM_FIELD_TO_COLUMN,
        _niam_key,
    )

    if workbook_path is None or not Path(workbook_path).exists():
        return 0, f"Workbook not found at {workbook_path}."

    wb = load_workbook(str(workbook_path))
    if "RITM_INPUT" not in wb.sheetnames:
        return 0, "RITM_INPUT sheet is missing from the workbook."
    ws = wb["RITM_INPUT"]

    header = {}
    for cell in ws[1]:
        if cell.value is not None:
            header[str(cell.value).strip()] = cell.column

    editable_cols = {
        field: header[NIAM_FIELD_TO_COLUMN[field]]
        for field in NIAM_EDITABLE_FIELDS
        if NIAM_FIELD_TO_COLUMN.get(field) in header
    }
    col_sr = header.get("SR OR CHANGE NO")
    col_access = header.get("Access Type")
    if not (col_sr and col_access):
        return 0, "Workbook is missing the SR/Access Type key columns."

    updated = 0
    for row_idx in range(2, ws.max_row + 1):
        key = (
            _niam_key(ws.cell(row=row_idx, column=col_sr).value),
            _niam_key(ws.cell(row=row_idx, column=col_access).value),
        )
        values = updates.get(key)
        if not values:
            continue
        for field, value in values.items():
            col = editable_cols.get(field)
            if col:
                ws.cell(row=row_idx, column=col).value = value
        updated += 1

    wb.save(str(workbook_path))
    return updated, None


@require_POST
@login_required(login_url="login")
@module_access_json("niam_template_db")
@handle_exceptions
def save_niam_template_changes(request):
    """
    Save the editable NIAM columns for the visible rows.

    Rows may be saved at any stage: blank values are allowed (a freshly fetched
    CR is a placeholder that still needs its NIAM details), while any value that
    is supplied for a list column must be one of the allowed options. Values are
    written to both NIAMTicketGenerationTable and the dated RITM workbook.
    """
    from dashboard.models import NIAMTicketGenerationTable
    from dashboard.task_modules.dependencies.extra_dependencies import (
        NIAM_EDITABLE_FIELDS,
        _niam_key,
        niam_dropdown_options,
        renumber_niam_sno,
    )
    from .Region_CRs.views import _user_can_edit_region_crs

    if not _user_can_edit_region_crs(request.user):
        return JsonResponse(
            {"ok": False, "message": "Not authorized to edit the NIAM template."},
            status=403,
        )

    selected_regions = get_selected_regions(request)
    if not selected_regions:
        return JsonResponse(
            {"ok": False, "message": "Select at least one region on CR Planning before editing."},
            status=403,
        )

    lock_conflicts = {
        conflict["region"]: conflict["locked_by"]
        for conflict in _locked_by_others(request.user, selected_regions)
    }

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(
            {"ok": False, "message": "Invalid request body."}, status=400
        )

    date_str = (payload.get("date") or "").strip()
    rows = payload.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return JsonResponse(
            {"ok": False, "message": "No rows to save."}, status=400
        )

    options = niam_dropdown_options()

    # The browser sends row ids as strings (data attributes). Some stored values
    # may predate the current option lists, so an unchanged value is accepted
    # even when it is no longer offered in the dropdown.
    requested_ids = []
    for row in rows:
        try:
            requested_ids.append(int(row.get("id")))
        except (TypeError, ValueError):
            continue
    current_values = {}
    current_regions = {}
    if requested_ids:
        for obj in NIAMTicketGenerationTable.objects.using("default").filter(
            pk__in=requested_ids
        ):
            current_values[obj.pk] = {
                field: (getattr(obj, field) or "").strip()
                for field in NIAM_EDITABLE_FIELDS
            }
            current_regions[obj.pk] = region_for_niam_row(obj)

    errors = []
    cleaned = []
    for idx, row in enumerate(rows):
        try:
            row_id = int(row.get("id"))
        except (TypeError, ValueError):
            errors.append({"row": idx, "message": "Missing or invalid row id."})
            continue

        # Never trust the browser's region claim: recompute it from the stored
        # node details and refuse rows outside the persisted selection.
        row_region = current_regions.get(row_id, "")
        if row_region not in selected_regions:
            errors.append({
                "row": idx,
                "message": (
                    "This row belongs to an unselected region"
                    + (f" ({row_region})" if row_region else "")
                    + ". Select it on CR Planning first."
                ),
            })
            continue

        if row_region in lock_conflicts:
            errors.append({
                "row": idx,
                "message": (
                    "This row's region is currently locked by "
                    f"{lock_conflicts[row_region]}."
                ),
            })
            continue

        values = {}
        for field in NIAM_EDITABLE_FIELDS:
            raw = row.get(field)
            value = ("" if raw is None else str(raw)).strip()
            allowed = options.get(field) or []
            unchanged = value == current_values.get(row_id, {}).get(field)
            if value and allowed and value not in allowed and not unchanged:
                errors.append({
                    "row": idx,
                    "field": field,
                    "message": f"'{value}' is not an allowed value.",
                })
            values[field] = value
        cleaned.append({"id": row_id, "values": values})

    if errors:
        return JsonResponse(
            {
                "ok": False,
                "message": "Some rows have invalid values.",
                "errors": errors,
            },
            status=400,
        )

    updates_by_key = {}
    update_region_by_key = {}

    def _record_update(key, values, region):
        """Keep workbook writes scoped to the row's derived region."""
        updates_by_key[key] = values
        update_region_by_key[key] = region or ""

    renumber_dates = set()
    with transaction.atomic(using="default"):
        objects = {
            obj.pk: obj
            for obj in NIAMTicketGenerationTable.objects.using("default")
            .select_for_update()
            .filter(pk__in=[item["id"] for item in cleaned])
        }
        from dashboard.models import NIAMTicketGenerationTable
        for item in cleaned:
            obj = objects.get(item["id"])
            if obj is None:
                continue
            access_type_val = (item["values"].get("access_type") or "").strip()
            # Handle special case: "ADMIN and READWRITE" creates two rows
            if access_type_val.upper() == "ADMIN AND READWRITE":
                # Get all field values from original
                base_vals = {}
                for field in obj._meta.fields:
                    if field.name in ['id', 'pk']:
                        continue
                    base_vals[field.name] = getattr(obj, field.name)
                # Update base values with cleaned values
                for k, v in item["values"].items():
                    base_vals[k] = v
                # Create two rows: ADMIN and READWRITE
                # Delete original
                sr_key = obj.sr_or_change_number
                exec_date = obj.execution_date
                row_region = current_regions.get(obj.pk, "")
                old_access_key = _niam_key(obj.access_type)
                obj.delete()
                # Create first row
                base_vals['access_type'] = 'ADMIN'
                NIAMTicketGenerationTable.objects.using("default").create(**base_vals)
                # Create second row
                base_vals2 = dict(base_vals)
                base_vals2['access_type'] = 'READWRITE'
                NIAMTicketGenerationTable.objects.using("default").create(**base_vals2)
                _record_update(
                    (_niam_key(sr_key), old_access_key),
                    item["values"],
                    row_region,
                )
                renumber_dates.add(exec_date)
                continue
            # Check if reverting from split rows back to single
            # Look for other rows with same CR
            sr_key = obj.sr_or_change_number
            exec_date = obj.execution_date
            row_region = current_regions.get(obj.pk, "")
            old_access_key = _niam_key(obj.access_type)
            # Find if there are other rows for same (sr, exec_date) that would form the split
            related = list(NIAMTicketGenerationTable.objects.using("default").filter(
                sr_or_change_number=sr_key,
                execution_date=exec_date
            ).exclude(pk=obj.pk))
            # Only a change of access type can complete a split pair. Saving a row
            # whose access type is unchanged must not merge its sibling away.
            access_changed = access_type_val.upper() != (obj.access_type or "").strip().upper()
            if related and access_changed and access_type_val.upper() in ["ADMIN", "READWRITE"]:
                # Check if related has the other split value
                related_types = [(getattr(r, 'access_type') or '').strip().upper() for r in related]
                if set(related_types + [access_type_val.upper()]) == {"ADMIN", "READWRITE"}:
                    # Merge: keep one row with new access_type, delete others
                    # Collect all values from both
                    merged = {}
                    for r in [obj] + related:
                        for field in r._meta.fields:
                            if field.name in ['id', 'pk']:
                                continue
                            if field.name == 'access_type':
                                continue  # will set below
                            merged[field.name] = getattr(r, field.name)
                    # Apply cleaned values
                    for k, v in item["values"].items():
                        if k != 'access_type':
                            merged[k] = v
                    merged['access_type'] = access_type_val
                    # Delete all related
                    for r in related:
                        r.delete()
                    obj.delete()
                    NIAMTicketGenerationTable.objects.using("default").create(**merged)
                    _record_update(
                        (_niam_key(sr_key), old_access_key),
                        item["values"],
                        row_region,
                    )
                    renumber_dates.add(exec_date)
                    continue
            # Normal update
            old_access_key = _niam_key(obj.access_type)
            for field, value in item["values"].items():
                setattr(obj, field, value)
            obj.save(using="default", update_fields=list(item["values"].keys()))
            _record_update(
                (_niam_key(obj.sr_or_change_number), old_access_key),
                item["values"],
                current_regions.get(obj.pk, ""),
            )

        for renumber_date in renumber_dates:
            renumber_niam_sno(renumber_date, using="default", compact=True)

    workbook_updated = 0
    warning = None
    # The dated RITM workbook is named after the NIGHT (execution date - 1).
    # Derive the target(s) from the execution dates of the rows that were
    # saved; the page's selected date may be a range, so it cannot be used
    # directly to name the workbook.
    workbook_exec_dates = sorted(
        {
            obj.execution_date
            for obj in objects.values()
            if getattr(obj, "execution_date", None) is not None
        }
    )
    if workbook_exec_dates:
        try:
            for exec_date in workbook_exec_dates:
                night = datetime.combine(exec_date - timedelta(days=1), datetime.min.time())
                # Update the region workbook(s) the saved rows belong to.
                regions_for_date = sorted({
                    current_regions.get(obj.pk) or region_for_niam_row(obj)
                    for obj in objects.values()
                    if obj.execution_date == exec_date
                    and (current_regions.get(obj.pk) or region_for_niam_row(obj))
                }) or [region_paths.DEFAULT_REGION]
                for region_name in regions_for_date:
                    workbook_path = _niam_workbook_for_region(night, region_name)
                    region_updates = {
                        key: values
                        for key, values in updates_by_key.items()
                        if update_region_by_key.get(key) == region_name
                    }
                    count, warn = _write_niam_edits_to_workbook(
                        workbook_path, region_updates
                    )
                    workbook_updated += count
                    if warn and warning is None:
                        warning = warn
        except Exception as exc:  # never fail the DB save because of the file
            warning = (
                "Rows saved to the database, but the workbook could not be "
                f"updated: {exc}"
            )
            logger.error("NIAM workbook write-back failed: %s", exc, exc_info=True)
    else:
        warning = "No execution date on the saved rows, so the workbook was not updated."

    return JsonResponse({
        "ok": True,
        "updated": len(updates_by_key),
        "workbook_updated": workbook_updated,
        "warning": warning,
    })
