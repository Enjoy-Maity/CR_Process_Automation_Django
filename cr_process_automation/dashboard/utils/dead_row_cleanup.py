"""Shared dead-row cleanup logic for Copy-on-Write tables.

Used by the ``cleanup_dead_rows`` management command and by the optional
in-process background scheduler in ``dashboard.apps``. All database reads and
deletes are pinned to the ``default`` (primary) alias.
"""

import json
import logging
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import F, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

logger = logging.getLogger(__name__)

DB_ALIAS = "default"
STATE_FILENAME = "dead_row_cleanup_state.json"
DEFAULT_OLDER_THAN_DAYS = 7
DEFAULT_BATCH_SIZE = 500


def default_state_path() -> Path:
    """Path of the JSON state file under ``settings.LOGS_DIR``."""
    return Path(settings.LOGS_DIR) / STATE_FILENAME


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt_timezone.utc)
    return value.astimezone(dt_timezone.utc)


def read_last_success(state_path) -> datetime | None:
    """Return the last successful cleanup timestamp, or None if absent/invalid."""
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        stamp = data.get("last_success_at") or data.get("last_run")
        if not stamp:
            return None
        return _to_utc(datetime.fromisoformat(str(stamp)))
    except (OSError, ValueError, TypeError):
        return None


def write_last_success(state_path, now: datetime | None = None) -> None:
    """Atomically write the last successful cleanup timestamp to *state_path*."""
    now = now or timezone.now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt_timezone.utc)
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"last_success_at": now.isoformat()}, indent=2) + "\n"

    tmp_name = None
    replaced = False
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(payload)
            tmp_name = tmp.name
        # Windows antivirus / file-lock races can briefly make os.replace fail
        # with PermissionError when overwriting an existing state file.
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                replaced = True
                tmp_name = None
                break
            except PermissionError:
                if attempt == 4:
                    break
                time.sleep(0.02 * (attempt + 1))
        if not replaced:
            # Fallback non-atomic write; readers tolerate partial/corrupt JSON.
            path.write_text(payload, encoding="utf-8")
            if tmp_name:
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass
                tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def _latest_inactive_pks(model, batch_size: int) -> set:
    """PKs of the most recent inactive version per cr_no (version desc, pk desc)."""
    ranked = (
        model.objects.using(DB_ALIAS)
        .filter(is_active=False)
        .annotate(
            _rn=Window(
                expression=RowNumber(),
                partition_by=F("cr_no"),
                order_by=[F("version").desc(), F("pk").desc()],
            )
        )
        .filter(_rn=1)
    )
    return set(
        ranked.values_list("pk", flat=True).iterator(chunk_size=batch_size)
    )


def format_model_summary(stats: dict) -> str:
    """Format one model's cleanup summary for logs / CLI output."""
    line = (
        f"{stats['model']}: scanned={stats['scanned']}, "
        f"deleted={stats['deleted']}, kept={stats['kept']}, "
        f"elapsed={stats['elapsed']:.3f}s"
    )
    if stats.get("dry_run"):
        line += f" (dry-run: would_delete={stats['would_delete']})"
    return line


def cleanup_dead_rows(
    older_than_days=DEFAULT_OLDER_THAN_DAYS,
    batch_size=DEFAULT_BATCH_SIZE,
    keep_latest_inactive=True,
    dry_run=False,
) -> dict:
    """Delete old inactive CoW rows on ``default`` in bounded batches.

    Rows qualify when ``is_active=False`` and ``updated_at < now - older_than_days``.
    When ``keep_latest_inactive`` is True, the most recent inactive version per
    ``cr_no`` is always retained (needed by revert-to-previous-version flows).
    ``parent_reference`` uses ``on_delete=SET_NULL`` so surviving rows that
    reference a deleted row simply have their ``parent_reference_id`` set to NULL.

    Returns a summary dict with per-model entries under ``summary["models"]``
    (``scanned``, ``deleted``, ``kept``, ``would_delete``, ``elapsed``,
    ``dry_run``). In dry-run mode no DELETE is executed and ``deleted`` is 0.
    """
    from dashboard.models import MasterCRDatabase, SelectedDateTable

    batch_size = int(batch_size)
    if batch_size < 1:
        raise ValueError("batch_size must be a positive integer.")
    older_than_days = float(older_than_days)
    if older_than_days < 0:
        raise ValueError("older_than_days must be >= 0.")
    if isinstance(keep_latest_inactive, str):
        keep_latest_inactive = keep_latest_inactive.strip().lower() not in (
            "0", "false", "no", "off", "",
        )
    keep_latest_inactive = bool(keep_latest_inactive)
    dry_run = bool(dry_run)

    overall_start = time.monotonic()
    cutoff = timezone.now() - timedelta(days=older_than_days)
    summary = {
        "dry_run": dry_run,
        "older_than_days": older_than_days,
        "batch_size": batch_size,
        "keep_latest_inactive": keep_latest_inactive,
        "cutoff": cutoff.isoformat(),
        "models": {},
    }

    for model in (MasterCRDatabase, SelectedDateTable):
        model_start = time.monotonic()
        keep_pks = (
            _latest_inactive_pks(model, batch_size) if keep_latest_inactive else set()
        )
        scanned = 0
        deleted = 0
        kept = 0
        would_delete = 0
        last_pk = None

        while True:
            page = model.objects.using(DB_ALIAS).filter(
                is_active=False, updated_at__lt=cutoff
            )
            if last_pk is not None:
                page = page.filter(pk__gt=last_pk)
            batch_pks = list(
                page.order_by("pk").values_list("pk", flat=True)[:batch_size]
            )
            if not batch_pks:
                break
            last_pk = batch_pks[-1]
            scanned += len(batch_pks)

            if keep_pks:
                to_delete = [pk for pk in batch_pks if pk not in keep_pks]
            else:
                to_delete = batch_pks
            kept += len(batch_pks) - len(to_delete)
            would_delete += len(to_delete)

            if not dry_run and to_delete:
                with transaction.atomic(using=DB_ALIAS):
                    deleted_now = (
                        model.objects.using(DB_ALIAS)
                        .filter(
                            pk__in=to_delete,
                            is_active=False,
                            updated_at__lt=cutoff,
                        )
                        .delete()[0]
                    )
                deleted += deleted_now

        model_summary = {
            "model": model.__name__,
            "scanned": scanned,
            "deleted": deleted,
            "kept": kept,
            "would_delete": would_delete,
            "elapsed": round(time.monotonic() - model_start, 4),
            "dry_run": dry_run,
        }
        summary["models"][model.__name__] = model_summary
        logger.info(format_model_summary(model_summary))

    summary["scanned"] = sum(m["scanned"] for m in summary["models"].values())
    summary["deleted"] = sum(m["deleted"] for m in summary["models"].values())
    summary["kept"] = sum(m["kept"] for m in summary["models"].values())
    summary["would_delete"] = sum(
        m["would_delete"] for m in summary["models"].values()
    )
    summary["elapsed"] = round(time.monotonic() - overall_start, 4)
    return summary
