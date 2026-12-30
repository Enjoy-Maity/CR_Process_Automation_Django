"""Copy-on-Write deactivation helpers that keep the SQLite replica in sync.

Bulk ``QuerySet.update()`` bypasses Django model signals, so replica sync hooks
in ``dashboard.signals`` never fire for it. ``deactivate_record`` performs the
deactivation update on the requested database alias and explicitly triggers an
asynchronous master-to-replica copy when any row changed.

Imported directly by ``Tests.dashboard.test_dead_row_cleanup`` and intended
for CoW deactivation call sites that bypass ``Model.save()``/``delete()``.
"""
from django.utils import timezone

from .replica_sync import async_sync_master_to_replica


def deactivate_record(queryset, db_alias='default'):
    """Deactivate rows via ``.update()`` and trigger an async replica sync.

    Deactivates a queryset via ``.update()`` and manually triggers replica
    sync since ``.update()`` bypasses signals. Also stamps ``updated_at`` on
    models that track it (``CoWModel`` subclasses), so dead-row cleanup ages
    rows from deactivation time rather than creation time.

    Only rows matched by the already-filtered *queryset* are touched;
    ``version`` and ``created_at`` are not modified. Because updates use
    ``.update()``, ``post_save``/``post_delete`` signals are not emitted and
    the background replica sync is the mechanism that propagates the change
    to ``db.replica.sqlite3``. Note that ``async_sync_master_to_replica``
    always copies ``BASE_DIR/db.master.sqlite3`` regardless of *db_alias*.

    Args:
        queryset: ``QuerySet`` selecting the CoW rows to deactivate.
        db_alias: Database alias used for the ``UPDATE`` statement.

    Returns:
        Number of rows updated by ``QuerySet.update()`` (``int``).
    """
    values = {"is_active": False}
    if any(field.name == "updated_at" for field in queryset.model._meta.fields):
        values["updated_at"] = timezone.now()
    updated_count = queryset.using(db_alias).update(**values)
    if updated_count > 0:
        async_sync_master_to_replica()
    return updated_count
