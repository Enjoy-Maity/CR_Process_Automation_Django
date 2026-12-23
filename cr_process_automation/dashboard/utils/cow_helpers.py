from django.utils import timezone

from .replica_sync import async_sync_master_to_replica


def deactivate_record(queryset, db_alias='default'):
    """
    Deactivates a record via .update() and manually
    triggers replica sync since .update() bypasses signals.

    Also stamps updated_at on models that track it (CoWModel subclasses), so
    dead-row cleanup ages rows from deactivation time rather than creation time.
    """
    values = {"is_active": False}
    if any(field.name == "updated_at" for field in queryset.model._meta.fields):
        values["updated_at"] = timezone.now()
    updated_count = queryset.using(db_alias).update(**values)
    if updated_count > 0:
        async_sync_master_to_replica()
    return updated_count
