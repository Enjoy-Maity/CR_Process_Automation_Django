"""Shared run status per (task, night, region).

Dashboard badges must reflect what any user has done for the selected regions,
not which user happens to be looking at the page. A run publishes one marker per
selected region; the UI reduces those markers with boolean AND:

* ``Completed`` only when *every* selected region is Completed;
* ``Failed`` when *any* selected region is Failed;
* ``Pending`` otherwise (a region is still running or has no marker yet).

Markers live outside the artefact folders, so they never interfere with task
outputs or downloads, and no database schema change is required. Each marker
is stored at::

    <HOST_DOWNLOAD_FOLDER>/.task_status/<task_id>/<task_date_label>/<safe_region>.json

Imported by ``dashboard.views`` (badge status and run status publication)
and tested in ``Tests.dashboard.test_dashboard``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Iterable, List, Optional

from django.conf import settings

from .region_paths import all_region_files_ready, safe_region, task_date_label

logger = logging.getLogger(__name__)

COMPLETED = "Completed"
FAILED = "Failed"
PENDING = "Pending"
RUNNING = "Running"

STATUS_ROOT = ".task_status"


def status_path(task_id: int, selected_date: Any, region: Any = None) -> Path:
    """Return the marker file ``Path`` for one task, night and region.

    Lives under ``Path(settings.HOST_DOWNLOAD_FOLDER) / STATUS_ROOT /
    str(int(task_id)) / task_date_label(task_id, selected_date)`` with filename
    ``f"{safe_region(region)}.json"``. Does not create the directory or file.

    Args:
        task_id: Task identifier (coerced with ``int``).
        selected_date: Night date (parsed by ``task_date_label``).
        region: Region name; ``None`` maps to ``"all"`` via ``safe_region``.

    Returns:
        Full marker file ``Path``.
    """
    return (
        Path(settings.HOST_DOWNLOAD_FOLDER)
        / STATUS_ROOT
        / str(int(task_id))
        / task_date_label(task_id, selected_date)
        / f"{safe_region(region)}.json"
    )


def publish(
    task_id: int,
    selected_date: Any,
    regions: Optional[Iterable[Any]],
    status: str,
) -> List[Path]:
    """Write *status* into the marker for every selected region.

    Writes compact UTF-8 JSON ``{"status": "<status>"}`` to each region's
    marker, creating parent directories as needed. ``OSError`` per region is
    logged with traceback and skipped rather than aborting publication for
    the remaining regions. Writes are direct ``write_text`` calls (not atomic
    temp-file renames), so readers tolerate partial/invalid JSON by returning
    ``""``.

    Args:
        task_id: Task identifier.
        selected_date: Night date.
        regions: Iterable of selected regions (``None`` treated as empty).
        status: Status string to store (e.g. ``"Completed"``, ``"Failed"``).

    Returns:
        List of marker ``Path`` objects successfully written.
    """
    written: List[Path] = []
    for region in regions or []:
        path = status_path(task_id, selected_date, region)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"status": status}, separators=(",", ":")),
                encoding="utf-8",
            )
            written.append(path)
        except OSError:
            logger.exception("Could not write region status marker %s", path)
    return written


def _read_status(path: Path) -> str:
    """Read the stripped ``"status"`` field from marker JSON at *path*.

    Returns ``""`` when the file is missing/unreadable, contains invalid JSON,
    or is not a JSON object (any ``AttributeError``/``TypeError``/``ValueError``
    from parsing is treated as "no marker").
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("status", "")).strip()
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def combined_status(
    task_id: int,
    selected_date: Any,
    regions: Optional[Iterable[Any]],
) -> str:
    """Reduce per-region markers to one badge status (boolean AND).

    ``Failed`` wins if any marker reads ``"Failed"``; ``Completed`` requires
    every marker to read ``"Completed"``. When *no* marker contains a status
    string at all, falls back to ``all_region_files_ready`` for artefacts
    produced before status markers existed. Otherwise returns ``Pending``.
    Empty *regions* returns ``Pending`` immediately.

    Args:
        task_id: Task identifier.
        selected_date: Night date.
        regions: Iterable of selected regions to aggregate over.

    Returns:
        One of ``COMPLETED`` (``"Completed"``), ``FAILED`` (``"Failed"``) or
        ``PENDING`` (``"Pending"``).
    """
    region_names = list(regions or [])
    if not region_names:
        return PENDING

    statuses = [
        _read_status(status_path(task_id, selected_date, region))
        for region in region_names
    ]
    if any(status == FAILED for status in statuses):
        return FAILED
    if all(status == COMPLETED for status in statuses):
        return COMPLETED
    # Older artefacts have no marker; existing files for every region still
    # mean the work was completed before shared status tracking existed. Only
    # fall back when there is no marker at all: a Running or Pending marker
    # must not be overridden by artefacts the live run has already produced.
    if not any(statuses) and all_region_files_ready(
        task_id, selected_date, region_names
    ):
        return COMPLETED
    return PENDING
