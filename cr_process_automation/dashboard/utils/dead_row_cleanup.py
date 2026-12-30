"""Shared dead-row cleanup logic for Copy-on-Write tables.

Used by the ``cleanup_dead_rows`` management command and by the optional
in-process background scheduler in ``dashboard.apps``. All database reads and
deletes are pinned to the ``default`` (primary) alias.

Concurrency: each run is guarded by a non-blocking cross-process file lock
(``dashboard.utils.file_locks.file_lock``) so concurrent workers never run the
cleaner simultaneously; a process finding the lock busy skips immediately.

Deployment grace period: migration ``0015_cow_timestamps`` backfills pre-existing
rows with the migration time as ``created_at``/``updated_at``, so pre-existing
dead rows are not purged until ``older_than_days`` (default 7) after deployment.

This module deletes and reads rows only; writing the last-success state file
is left to the caller (scheduler in ``dashboard.apps`` or CLI command) after a
non-skipped run. Tested by ``Tests.dashboard.test_dead_row_cleanup``.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from dashboard.utils.file_locks import file_lock

logger = logging.getLogger(__name__)

DB_ALIAS = "default"
STATE_FILENAME = "dead_row_cleanup_state.json"
DEFAULT_OLDER_THAN_DAYS = 7
DEFAULT_BATCH_SIZE = 500
MODEL_NAMES = ("MasterCRDatabase", "SelectedDateTable")


def default_state_path() -> Path:
    """Path of the JSON state file under ``settings.LOGS_DIR``."""
    return Path(settings.LOGS_DIR) / STATE_FILENAME


def cleanup_lock_path() -> Path:
    """Base path for the cleanup interprocess lock (``.lock`` appended)."""
    return Path(settings.LOGS_DIR) / "dead_row_cleanup"


def _to_utc(value: datetime) -> datetime:
    """Return *value* as a timezone-aware UTC ``datetime`` (naive assumed UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=dt_timezone.utc)
    return value.astimezone(dt_timezone.utc)


def read_last_success(state_path) -> datetime | None:
    """Return the last successful cleanup timestamp, or None if absent/invalid.

    Reads JSON from *state_path* (expected to be an object) and parses
    ``last_success_at`` (or the legacy ``last_run`` key) via
    ``datetime.fromisoformat``, normalised to UTC by ``_to_utc``. Never raises
    for missing files, permission errors, invalid JSON, non-dict payloads,
    missing/empty timestamps, or unparseable ISO strings - all return ``None``
    so the scheduler treats cleanup as due.

    Args:
        state_path: Path to the JSON state file.

    Returns:
        Timezone-aware UTC ``datetime``, or ``None``.
    """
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


def write_last_success(state_path, now: datetime | None = None) -> bool:
    """Atomically write last-success timestamp; never do a partial direct write.

    Returns True when written. On failure (after brief retries for transient
    Windows lock contention) logs an error, leaves the previous state intact,
    and returns False so the next scheduler check can safely try again.

    ``now`` defaults to ``timezone.now()`` (naive datetimes are assumed UTC).
    Serialises ``{"last_success_at": now.isoformat()}`` to a temporary file in
    the same directory (``delete=False``), then atomically swaps it into place
    with ``os.replace`` (up to 5 attempts with ``0.02 * (attempt + 1)`` second
    sleeps between failures). Never raises on ``OSError``; partial temporary
    files are removed best-effort in ``finally``.

    Args:
        state_path: Destination JSON file path.
        now: Optional timestamp to record (defaults to current time).

    Returns:
        True if ``os.replace`` succeeded, False otherwise.
    """
    now = now or timezone.now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt_timezone.utc)
    path = Path(state_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.error(
            "Could not create directory for cleanup state file %s; "
            "leaving previous state unchanged.",
            path,
            exc_info=True,
        )
        return False

    payload = json.dumps({"last_success_at": now.isoformat()}, indent=2) + "\n"
    tmp_name = None
    try:
        # Same directory keeps the temp file on one volume for atomic os.replace.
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
        last_exc = None
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                tmp_name = None
                return True
            except OSError as exc:
                last_exc = exc
                time.sleep(0.02 * (attempt + 1))
        logger.error(
            "Could not atomically replace cleanup state file %s (%s); "
            "leaving previous state unchanged.",
            path,
            last_exc,
        )
        return False
    except OSError:
        logger.error(
            "Could not write cleanup state file %s; leaving previous state unchanged.",
            path,
            exc_info=True,
        )
        return False
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def _newer_inactive_exists(model):
    """EXISTS (newer inactive row for same cr_no) correlated to the outer row.

    "Newer" = higher ``version``, tie-broken by higher ``pk``. Evaluating this
    at SELECT/DELETE time (inside the delete transaction) enforces
    keep-latest-inactive atomically without an in-memory set of all inactive PKs.
    """
    newer = (
        model.objects.using(DB_ALIAS)
        .filter(is_active=False, cr_no=OuterRef("cr_no"))
        .filter(
            Q(version__gt=OuterRef("version"))
            | (Q(version=OuterRef("version")) & Q(pk__gt=OuterRef("pk")))
        )
    )
    return Exists(newer)


def format_model_summary(stats: dict) -> str:
    """Format one model's cleanup summary for logs / CLI output.

    When ``stats["skipped"]`` is truthy, returns
    ``"<model>: skipped (another cleanup process holds the lock)"``. Otherwise
    formats ``scanned``, ``deleted``, ``kept`` and ``elapsed`` (to 3 decimals),
    appending ``(dry-run: would_delete=<n>)`` when ``dry_run`` is truthy.

    Args:
        stats: Per-model summary dict (or top-level dict with ``model`` set)
            containing the keys above.

    Returns:
        Single-line human-readable summary string.
    """
    if stats.get("skipped"):
        return f"{stats['model']}: skipped (another cleanup process holds the lock)"
    line = (
        f"{stats['model']}: scanned={stats['scanned']}, "
        f"deleted={stats['deleted']}, kept={stats['kept']}, "
        f"elapsed={stats['elapsed']:.3f}s"
    )
    if stats.get("dry_run"):
        line += f" (dry-run: would_delete={stats['would_delete']})"
    return line


def _empty_summary(
    older_than_days, batch_size, keep_latest_inactive, dry_run, *, skipped=False
) -> dict:
    """Build a zeroed cleanup summary dict for ``MODEL_NAMES``.

    Populates ``dry_run``, ``skipped``, ``older_than_days``, ``batch_size``,
    ``keep_latest_inactive``, per-model dicts under ``models`` (keyed by names
    in ``MODEL_NAMES``) and zeroed aggregate counters (``scanned``, ``deleted``,
    ``kept``, ``would_delete``, ``elapsed``). Does not include ``"cutoff"``
    (the unlocked runner adds ``cutoff`` on non-skipped runs, so skipped
    summaries omit it).
    """
    models = {}
    for name in MODEL_NAMES:
        models[name] = {
            "model": name,
            "scanned": 0,
            "deleted": 0,
            "kept": 0,
            "would_delete": 0,
            "elapsed": 0.0,
            "dry_run": dry_run,
            "skipped": skipped,
        }
    return {
        "dry_run": dry_run,
        "skipped": skipped,
        "older_than_days": older_than_days,
        "batch_size": batch_size,
        "keep_latest_inactive": keep_latest_inactive,
        "models": models,
        "scanned": 0,
        "deleted": 0,
        "kept": 0,
        "would_delete": 0,
        "elapsed": 0.0,
    }


def cleanup_dead_rows(
    older_than_days=DEFAULT_OLDER_THAN_DAYS,
    batch_size=DEFAULT_BATCH_SIZE,
    keep_latest_inactive=True,
    dry_run=False,
    *,
    _lock_held=False,
) -> dict:
    """Delete old inactive CoW rows on ``default`` in bounded batches.

    Rows qualify when ``is_active=False`` and ``updated_at < now - older_than_days``.
    When ``keep_latest_inactive`` is True, candidates are further restricted by
    ``EXISTS (a newer inactive version for the same cr_no)`` evaluated at delete
    time, so the most recent inactive version per ``cr_no`` is always kept.

    Summary semantics per model:
      - ``scanned``: old inactive candidate rows examined across batches.
      - ``deleted``: rows actually deleted (from ``.delete()[1]`` for this model
        label; 0 on dry-run).
      - ``kept``: candidate rows surviving after the run (``old_qs.count()``).
      - ``would_delete``: rows matching the delete filter (== ``deleted`` on a
        real run; 0 on dry-run).

    Non-blocking interprocess lock: if another cleanup is running, returns a
    summary with ``skipped=True`` and touches nothing. Pass ``_lock_held=True``
    only when the caller already holds ``file_lock(cleanup_lock_path())``.

    Arguments are normalised before locking: ``batch_size`` to ``int`` (>= 1)
    and ``older_than_days`` to ``float`` (>= 0). String ``keep_latest_inactive``
    values ``"0"``, ``"false"``, ``"no"``, ``"off"`` and ``""`` (case-insensitive,
    stripped) map to False; other strings and values use ``bool()``. ``dry_run``
    uses ``bool(dry_run)``. ``_lock_held=True`` also avoids self-deadlock because
    ``file_lock`` uses a non-reentrant ``threading.Lock``.

    Args:
        older_than_days: Minimum age in days of ``updated_at`` since deactivation.
        batch_size: Maximum PKs examined per keyset page.
        keep_latest_inactive: Keep newest inactive version per ``cr_no``.
        dry_run: Count matching rows without deleting any.
        _lock_held: Internal flag indicating caller already holds the cleanup lock.

    Returns:
        Summary dict with aggregate counters, ``cutoff`` ISO timestamp (when not
        skipped) and per-model breakdowns under ``models``.

    Raises:
        ValueError: If ``batch_size < 1`` or ``older_than_days < 0`` (raised
            before acquiring the lock).
    """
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

    if _lock_held:
        return _cleanup_dead_rows_unlocked(
            older_than_days, batch_size, keep_latest_inactive, dry_run
        )

    with ExitStack() as stack:
        try:
            stack.enter_context(
                file_lock(cleanup_lock_path(), timeout=0, poll=0.05)
            )
        except TimeoutError:
            logger.info(
                "Dead-row cleanup skipped: another cleanup process holds the lock."
            )
            return _empty_summary(
                older_than_days,
                batch_size,
                keep_latest_inactive,
                dry_run,
                skipped=True,
            )
        return _cleanup_dead_rows_unlocked(
            older_than_days, batch_size, keep_latest_inactive, dry_run
        )


def _cleanup_dead_rows_unlocked(
    older_than_days, batch_size, keep_latest_inactive, dry_run
) -> dict:
    """Delete old inactive rows in keyset-paginated batches without locking.

    Internal implementation called by ``cleanup_dead_rows`` once the file lock
    is held (or ``_lock_held=True`` was asserted). Processes ``MasterCRDatabase``
    then ``SelectedDateTable`` on ``DB_ALIAS`` (``"default"``), filtering
    ``is_active=False`` and ``updated_at < cutoff`` (``cutoff`` computed once at
    start as ``timezone.now() - timedelta(days=older_than_days)``). Pages
    through ``pk__gt=last_pk`` ordered by ``pk`` so rows deleted mid-scan never
    shift subsequent pages. Deletes inside ``transaction.atomic(using=DB_ALIAS)``
    and counts only rows for this model's ``_meta.label`` (ignoring cascaded
    rows in ``deleted``). ``kept`` is ``old_qs.count()`` after all batches.

    Does not acquire the file lock and does not call ``write_last_success``
    (state-file updates belong to the caller after a non-skipped run).

    Args:
        older_than_days: Already-normalised float >= 0.
        batch_size: Already-normalised int >= 1.
        keep_latest_inactive: Already-normalised bool.
        dry_run: When True, count ``would_delete`` without deleting.

    Returns:
        Summary dict with ``cutoff`` ISO string, per-model dicts keyed by model
        class name and summed aggregate counters/timings (elapsed rounded to
        4 decimal places).
    """
    from dashboard.models import MasterCRDatabase, SelectedDateTable

    overall_start = time.monotonic()
    cutoff = timezone.now() - timedelta(days=older_than_days)
    summary = _empty_summary(
        older_than_days, batch_size, keep_latest_inactive, dry_run, skipped=False
    )
    summary["cutoff"] = cutoff.isoformat()
    summary["models"] = {}

    for model in (MasterCRDatabase, SelectedDateTable):
        model_start = time.monotonic()
        old_qs = model.objects.using(DB_ALIAS).filter(
            is_active=False, updated_at__lt=cutoff
        )
        label = model._meta.label
        scanned = 0
        deleted = 0
        would_delete = 0
        last_pk = None

        while True:
            # Keyset paging (pk > last_pk) never skips rows as earlier pages are deleted.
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

            # Keep-latest-inactive is re-evaluated inside the delete query itself.
            del_qs = model.objects.using(DB_ALIAS).filter(
                pk__in=batch_pks, is_active=False, updated_at__lt=cutoff
            )
            if keep_latest_inactive:
                del_qs = del_qs.filter(_newer_inactive_exists(model))

            if dry_run:
                would_delete += del_qs.count()
            else:
                with transaction.atomic(using=DB_ALIAS):
                    _, deleted_by_label = del_qs.delete()
                deleted_now = deleted_by_label.get(label, 0)
                deleted += deleted_now
                would_delete += deleted_now

        # Kept = scanned candidate rows that survived (not precomputed guesses).
        kept = old_qs.count()
        model_summary = {
            "model": model.__name__,
            "scanned": scanned,
            "deleted": deleted,
            "kept": kept,
            "would_delete": would_delete,
            "elapsed": round(time.monotonic() - model_start, 4),
            "dry_run": dry_run,
            "skipped": False,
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
