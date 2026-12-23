import json
import logging
import os
import sys
import threading
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.apps import AppConfig

logger = logging.getLogger(__name__)

# Dead-row cleanup scheduler state (process-local).
_CLEANUP_THREAD_LOCK = threading.Lock()
_CLEANUP_THREAD_STARTED = False
_CLEANUP_STOP_EVENT = threading.Event()
_MANAGE_PROG_NAMES = {"manage.py", "django-admin", "django-admin.py", "django-admin.exe"}

# Serialises the one-off startup work across waitress/gunicorn threads. An
# RLock is required because the seed's first query recursively emits
# connection_created while this handler is still holding the lock.
_STARTUP_LOCK = threading.RLock()
_STARTUP_SEEDED = False
_STARTUP_RECONCILED = False

# TaskRun rows only ever use Running/Queued while a worker owns them. Anything
# still in one of those states after a process start belonged to a worker that
# died with the previous process.
STALE_TASK_RUN_STATUSES = {"Queued", "Running"}

# Runtime contexts are process-local; these are the statuses that mean a worker
# is still active and must not be closed by the reconciliation query.
ACTIVE_RUNTIME_STATUSES = {
    "Running",
    "Waiting for Password",
    "Waiting for OTP",
    "Waiting for Sign-in Approval",
}


def reconcile_stale_task_runs() -> int:
    """Close TaskRun rows abandoned by a previous application process.

    ``RUN_REGISTRY`` cannot survive a restart, so an active row in the database
    has no live worker here. Keep any run key that is still active in *this*
    process, then mark the rest unsuccessful with a clear completion time.
    """
    from django.utils import timezone

    from dashboard.models import TaskRun
    from dashboard.utils.task_runtime import RUN_REGISTRY

    active_run_keys = {
        str(ctx.get("run_key", ""))
        for ctx in RUN_REGISTRY.all_contexts()
        if ctx.get("status") in ACTIVE_RUNTIME_STATUSES and ctx.get("run_key")
    }

    rows = TaskRun.objects.using("default").filter(
        status__in=STALE_TASK_RUN_STATUSES
    )
    if active_run_keys:
        rows = rows.exclude(run_key__in=list(active_run_keys))

    return rows.update(
        status="Unsuccessful",
        message="Interrupted by application restart; re-run the task if needed.",
        completed_at=timezone.now(),
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt_timezone.utc)
    return value.astimezone(dt_timezone.utc)


def should_run_cleanup(state_path, now, retention_days) -> bool:
    """Pure scheduling decision: True if a cleanup is due at *now*.

    Due when no last-successful-run record exists (never run before, missing or
    unreadable state file) or when ``now - last_success >= retention_days`` days.
    Does not touch the database and never raises on missing/corrupt state.
    """
    last_success = None
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            stamp = data.get("last_success_at") or data.get("last_run")
            if stamp:
                last_success = datetime.fromisoformat(str(stamp))
    except (OSError, ValueError, TypeError):
        last_success = None

    if last_success is None:
        return True
    return (_as_utc(now) - _as_utc(last_success)) >= timedelta(
        days=float(retention_days)
    )


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def _should_autostart_cleanup_thread(argv=None, environ=None) -> bool:
    """Decide whether ready() may launch the background cleanup thread."""
    argv = sys.argv if argv is None else argv
    environ = os.environ if environ is None else environ

    enabled = str(environ.get("DEAD_ROW_CLEANUP_AUTOSTART", "1")).strip().lower()
    if enabled in {"0", "false", "no", "off"}:
        return False

    args = [str(a) for a in argv]
    if not args:
        return False
    prog = os.path.basename(args[0]).lower()
    parent_dir = os.path.basename(os.path.dirname(args[0])).lower()

    # Never start in test runs (manage.py test, python -m django test,
    # pytest / py.test / python -m pytest).
    if (
        prog.startswith("pytest")
        or prog.startswith("py.test")
        or (prog == "__main__.py" and parent_dir == "pytest")
    ):
        return False
    if len(args) > 1 and args[1].lower() in {"test", "testserver"}:
        return False

    subcommand = args[1].lower() if len(args) > 1 else ""
    # Match manage.py / django-admin / `python -m django` explicitly so
    # `python -m waitress` / `python -m gunicorn` (__main__.py) are allowed.
    is_manage_entry = (
        prog in _MANAGE_PROG_NAMES
        or prog.endswith("manage.py")
        or prog.startswith("django-admin")
        or (prog == "__main__.py" and parent_dir == "django")
    )
    if is_manage_entry:
        # One-off management commands (migrate, makemigrations, shell,
        # cleanup_dead_rows, bare `manage.py`, ...) must never spawn a daemon.
        if subcommand != "runserver":
            return False
        if "--noreload" in args[2:]:
            return True
        # Autoreload parent sets RUN_MAIN only for the child process.
        return str(environ.get("RUN_MAIN", "")).strip().lower() == "true"

    # Long-lived non-manage entrypoints (wsgi.py, waitress-serve, gunicorn, ...).
    return True


def _cow_timestamps_migration_applied() -> bool:
    """True once dashboard.0015_cow_timestamps (created_at/updated_at) is applied."""
    from django.db import connections
    from django.db.migrations.recorder import MigrationRecorder

    try:
        recorder = MigrationRecorder(connections["default"])
        if not recorder.has_table():
            return False
        return recorder.migration_qs.filter(
            app="dashboard", name="0015_cow_timestamps"
        ).exists()
    except Exception:
        logger.exception(
            "Could not check MigrationRecorder for dashboard.0015_cow_timestamps."
        )
        return False


def _run_scheduled_cleanup_once() -> bool:
    """Run scheduled cleanup once if due and lock is free; return True if it ran.

    Guards:
      - Requires dashboard.0015_cow_timestamps recorded in MigrationRecorder.
      - Uses a non-blocking cross-process file lock around check + cleanup +
        state update, so concurrent workers never run the cleaner twice; if
        the lock is busy this returns False immediately (skip).
      - Re-checks should_run_cleanup inside the lock (double-checked) so a
        worker that queued behind a finished run does not immediately repeat it.
      - State file is updated only after cleanup completes, and atomically.
    """
    from django.db import close_old_connections
    from django.utils import timezone

    from dashboard.utils.dead_row_cleanup import (
        cleanup_dead_rows,
        cleanup_lock_path,
        default_state_path,
        write_last_success,
    )
    from dashboard.utils.file_locks import file_lock

    if not _cow_timestamps_migration_applied():
        logger.info(
            "Skipping dead-row cleanup: dashboard.0015_cow_timestamps is not applied."
        )
        return False

    state_path = default_state_path()
    retention_days = _env_float("DEAD_ROW_RETENTION_DAYS", 7)
    if retention_days < 0:
        retention_days = 7.0

    close_old_connections()
    try:
        if not should_run_cleanup(state_path, timezone.now(), retention_days):
            return False

        with ExitStack() as stack:
            try:
                stack.enter_context(
                    file_lock(cleanup_lock_path(), timeout=0, poll=0.05)
                )
            except TimeoutError:
                logger.info("Scheduled dead-row cleanup skipped: lock busy.")
                return False

            if not should_run_cleanup(state_path, timezone.now(), retention_days):
                return False
            summary = cleanup_dead_rows(
                older_than_days=retention_days, _lock_held=True
            )
            if summary.get("skipped"):
                return False
            write_last_success(state_path, timezone.now())
            return True
    finally:
        close_old_connections()


def _dead_row_cleanup_loop():
    check_hours = _env_float("DEAD_ROW_CLEANUP_CHECK_HOURS", 24)
    if check_hours <= 0:
        check_hours = 24.0
    interval_seconds = check_hours * 3600.0

    # Check once at startup (state file prevents frequent runs), then sleep.
    while not _CLEANUP_STOP_EVENT.is_set():
        try:
            _run_scheduled_cleanup_once()
        except Exception:
            logger.exception("Scheduled dead-row cleanup check failed.")
        if _CLEANUP_STOP_EVENT.wait(interval_seconds):
            break


def start_dead_row_cleanup_thread():
    """Start the daemon cleanup thread at most once per process (if allowed).

    Intended for development and single-process deployments. For multi-worker
    production (gunicorn/waitress with several workers), prefer an external
    scheduler (cron / systemd timer / Windows Task Scheduler) running
    ``python manage.py cleanup_dead_rows`` every 7 days with
    ``DEAD_ROW_CLEANUP_AUTOSTART=0``. Even if left enabled on several workers,
    the interprocess file lock and JSON state file keep concurrent runs safe.
    """
    global _CLEANUP_THREAD_STARTED
    if not _should_autostart_cleanup_thread():
        return None

    with _CLEANUP_THREAD_LOCK:
        if _CLEANUP_THREAD_STARTED:
            return None
        _CLEANUP_THREAD_STARTED = True

    thread = threading.Thread(
        target=_dead_row_cleanup_loop,
        name="dead-row-cleanup",
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        with _CLEANUP_THREAD_LOCK:
            _CLEANUP_THREAD_STARTED = False
        raise
    logger.info("Started dead-row cleanup daemon thread.")
    return thread


# class DashboardConfig(AppConfig):
#     default_auto_field = 'django.db.models.BigAutoField'
#     name = 'dashboard'

class DashboardConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "dashboard"

    def ready(self):
        """
        Import signals when the app is fully loaded.
        This is the Django-recommended way to register signals.
        """
        import dashboard.signals  # noqa: F401

        # Seed NIAM reference tables (admin-editable data in niam_seed) and
        # reconcile abandoned TaskRun rows lazily, on the first database
        # connection instead of from ready(): querying the DB here triggers
        # Django's "Accessing the database during app initialization" warning,
        # and an unreachable DB used to make startup work fail silently.
        from django.db.backends.signals import connection_created

        # weak=False keeps the bound staticmethod alive: Django stores receiver
        # weakrefs by default, and a freshly-bound staticmethod would otherwise
        # be garbage-collected before the lazy DB connection is opened.
        connection_created.connect(
            self._on_first_connection,
            dispatch_uid="dashboard.startup_tasks",
            weak=False,
        )

        # Optional 7-day dead-row cleanup daemon. Never runs during tests,
        # one-off management commands, or the runserver reloader parent.
        try:
            start_dead_row_cleanup_thread()
        except Exception:
            logger.exception("Failed to start dead-row cleanup thread.")

    @staticmethod
    def _on_first_connection(sender, connection, **kwargs):
        # The first connection may be the read replica (read queries are routed
        # there), so do not gate startup work on connection.alias == "default".
        # The seed/reconcile queries below explicitly use the default alias.
        DashboardConfig._seed_niam_reference_tables(sender, connection, **kwargs)
        DashboardConfig._reconcile_stale_task_runs_once()

    @staticmethod
    def _seed_niam_reference_tables(sender, connection, **kwargs):
        global _STARTUP_SEEDED
        with _STARTUP_LOCK:
            if _STARTUP_SEEDED:
                return
            # Set before the first query: that query emits connection_created
            # again, and the re-entrant call must not seed a second time.
            _STARTUP_SEEDED = True
            try:
                from dashboard.niam_seed import seed_niam_reference_tables

                seed_niam_reference_tables()
            except Exception:
                _STARTUP_SEEDED = False
                logger.exception("Failed to seed NIAM reference tables.")

    @staticmethod
    def _reconcile_stale_task_runs_once():
        global _STARTUP_RECONCILED
        with _STARTUP_LOCK:
            if _STARTUP_RECONCILED:
                return
            _STARTUP_RECONCILED = True
            try:
                count = reconcile_stale_task_runs()
            except Exception:
                _STARTUP_RECONCILED = False
                logger.exception("Failed to reconcile stale TaskRun rows.")
                return
            if count:
                logger.info("Closed %s stale TaskRun row(s) after restart.", count)
