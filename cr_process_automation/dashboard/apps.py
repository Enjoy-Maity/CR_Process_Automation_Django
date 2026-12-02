import logging
import threading

from django.apps import AppConfig

logger = logging.getLogger(__name__)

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
