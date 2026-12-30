"""Copy the master SQLite database to the read replica via SQLite's backup API.

Both database paths are fixed filenames under ``settings.BASE_DIR``
(``db.master.sqlite3`` and ``db.replica.sqlite3``), not looked up from Django's
``DATABASES`` setting. A process-local ``threading.Lock`` prevents overlapping
backups within this process; each sync is non-blocking and skips immediately
when another sync already holds the lock. Errors are logged, never raised to
the triggering request or signal handler.

Imported by ``dashboard.signals`` (``post_save``/``post_delete`` receivers)
and ``dashboard.utils.cow_helpers`` (after bulk updates that bypass signals).
"""
import sqlite3
import logging
import threading
from django.conf import settings
import os

logger = logging.getLogger(__name__)

# Thread lock to prevent simultaneous backup conflicts
_sync_lock = threading.Lock()

def sync_master_to_replica():
    """Sync the master SQLite DB to the replica, skipping if already running.

    Syncs ``db.master.sqlite3`` to ``db.replica.sqlite3`` using
    ``sqlite3.Connection.backup``. Thread-safe within the process via a
    non-blocking lock to prevent concurrent backup conflicts. Returns early
    (logging, never raising) when the master file is missing or another sync
    holds the lock; backup exceptions are caught, logged with traceback, and
    suppressed while connections and the lock are always released.

    Returns:
        None.
    """
    base_dir = settings.BASE_DIR
    master_path = os.path.join(base_dir, "db.master.sqlite3")
    replica_path = os.path.join(base_dir, "db.replica.sqlite3")

    if not os.path.exists(master_path):
        logger.error("Master DB not found during replica sync.")
        return

    # Non-blocking lock: skip sync if one is already in progress
    acquired = _sync_lock.acquire(blocking=False)
    if not acquired:
        logger.warning("Replica sync skipped: another sync is already in progress.")
        return

    try:
        master_conn = sqlite3.connect(master_path)
        replica_conn = sqlite3.connect(replica_path)

        try:
            master_conn.backup(replica_conn)
            logger.info("Replica synced successfully after write operation.")
        except Exception as e:
            logger.error(f"Replica sync failed: {e}", exc_info=True)
        finally:
            master_conn.close()
            replica_conn.close()

    finally:
        _sync_lock.release()


def async_sync_master_to_replica():
    """Run ``sync_master_to_replica()`` in a background daemon thread.

    Runs ``sync_master_to_replica()`` in a background thread to prevent
    blocking the main request/response cycle. Starts a new daemon thread named
    ``"ReplicaSyncThread"`` per call and returns immediately without joining;
    overlapping threads simply skip inside ``sync_master_to_replica`` when the
    sync lock is already held.

    Returns:
        None.
    """
    sync_thread = threading.Thread(
        target=sync_master_to_replica,
        # Daemon thread so an unfinished sync never blocks process shutdown.
        daemon=True,
        name="ReplicaSyncThread"
    )
    sync_thread.start()

        