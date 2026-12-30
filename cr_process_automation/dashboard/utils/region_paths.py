"""
Region-scoped task output paths.

Every generated artefact lives under::

    settings.HOST_DOWNLOAD_FOLDER/{date}/{Task-Folder}/{region}/   (tasks 2, 4, 5)
    settings.HOST_DOWNLOAD_FOLDER/{date}/Plan_Files_Download/{region}/  (task 3)

The date label is owned by the calling task: tasks 1-5 keep the ``%d-%b-%y``
label while the NIAM workbooks keep ``%d_%b_%Y``.  Tasks 2, 3, 4 and 5 write
one artefact per selected region themselves; tasks 1 and 9 still write a
single artefact that is fanned out to every selected region folder.

The per-user consolidation files (built when the user clicks Download) live
under ``settings.HOST_DOWNLOAD_FOLDER/Users/<username>/<date>/<Task-Name>/``.

Environment templates (``RAW_REPORT_DOWNLOAD_FOLDER``, ``CR_HYGIENE_CHECKS_FILE``,
``PLAN_FILES_DOWNLOAD_FOLDER``, ``BPMS_CR_HYGIENE_CHECKS_FILE``,
``MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE``) own the task 1-5 locations and
receive ``date`` and ``region`` placeholders; an unset/empty environment
variable formats to ``Path()`` (see :func:`format_env_path`).

Imported by the region-aware task modules (tasks 1-5, NIAM task 9 and
``playwright_common_methods_``), ``dashboard.views``,
``dashboard.context_processors`` and sibling utility modules
(``consolidated_downloads``, ``niam_paths``, ``niam_region``, ``region_status``,
``role_paths``, ``selected_regions``, ``task_runtime``).
"""

from __future__ import annotations

import os
import re
import shutil
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, List, Optional

from dateutil import parser as date_parser
from django.conf import settings

REGION_KEYS = ("north", "west", "east", "south")
DEFAULT_REGION = "all"

# Tasks whose artefacts are written into a region folder.  Task 6 has no
# implementation in this repository yet, so it deliberately stays out.
REGION_TASK_IDS = (1, 2, 3, 4, 5, 9)

# Tasks that still write a single artefact (the first selected region) and
# need the views layer to copy it into every selected region folder.  Tasks
# 2, 3, 4 and 5 write per-region outputs natively now, so no fan-out is
# needed for them.
REGION_FANOUT_TASK_IDS = (1, 9)

TASK_FOLDER_ENV = {
    1: "RAW_REPORT_DOWNLOAD_FOLDER",
    2: "CR_HYGIENE_CHECKS_FILE",
    3: "PLAN_FILES_DOWNLOAD_FOLDER",
    4: "BPMS_CR_HYGIENE_CHECKS_FILE",
    5: "MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE",
}

# Folder name under Users/<username>/<date>/ that holds the consolidated
# download for one task.  Filesystem-safe variants of the task display names.
USER_TASK_FOLDER_NAMES = {
    2: "CR Hygiene Checks",
    3: "Install_Test_Plan_Downloads",
    4: "BPMS CR Hygiene Checks",
    5: "MOP_Attachment_Approvals",
}


def safe_region(region: Any = None) -> str:
    """Return a filesystem-safe, lowercase region folder name.

    ``None``, blank, or strings that contain no ``[a-z0-9_-]`` after cleaning
    return ``DEFAULT_REGION`` (``"all"``). Runs of disallowed characters become
    one ``_`` and leading/trailing ``_`` are stripped. Unlike
    ``selected_region_names``, this function does NOT restrict output to
    ``REGION_KEYS`` (arbitrary slugs like ``"all"`` or custom labels pass through).

    Args:
        region: Raw region value.

    Returns:
        Lowercase filesystem-safe folder segment.
    """
    if region is None:
        return DEFAULT_REGION
    text = str(region).strip().lower()
    if not text:
        return DEFAULT_REGION
    text = re.sub(r"[^a-z0-9_-]+", "_", text).strip("_")
    return text or DEFAULT_REGION


def safe_user_name(username: Any = None) -> str:
    """Return a filesystem-safe folder name for a logged-in user.

    Keeps case, replaces runs of characters outside ``[a-zA-Z0-9_.-]`` with
    ``_``, strips leading/trailing ``_`` and ``.``, and returns
    ``"unknown_user"`` for ``None`` or results that become empty.

    Args:
        username: Raw username value.

    Returns:
        Safe non-empty folder name string.
    """
    if username is None:
        return "unknown_user"
    text = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(username).strip()).strip("_.")
    return text or "unknown_user"


def selected_region_names(regions: Optional[Iterable[Any]]) -> List[str]:
    """Normalise the selected regions to unique, known region keys.

    Each item passes through ``safe_region``; values resolving to
    ``DEFAULT_REGION`` (``"all"``) or outside ``REGION_KEYS`` are skipped.
    Duplicate keys are removed while preserving first-seen order.

    Args:
        regions: Iterable of raw region values (``None`` treated as empty).

    Returns:
        Ordered list of unique keys from ``REGION_KEYS``.
    """
    result: List[str] = []
    for region in regions or []:
        name = safe_region(region)
        if name == DEFAULT_REGION:
            continue
        if name not in REGION_KEYS:
            continue
        if name not in result:
            result.append(name)
    return result


def regions_joined_with_and(regions: Optional[Iterable[Any]]) -> str:
    """Join selected region keys like ``'north_and_west'`` for file names.

    Uses ``selected_region_names`` for normalisation; returns ``"all"`` when
    no valid ``REGION_KEYS`` remain.

    Args:
        regions: Iterable of raw region values.

    Returns:
        ``"_and_"``-joined region keys or ``"all"``.
    """
    names = selected_region_names(regions)
    return "_and_".join(names) if names else "all"


def primary_region(regions: Optional[Iterable[Any]]) -> str:
    """Return the region a task writes first when a run has regions.

    A bare string is treated as a single region (not iterated character by
    character); otherwise the first element of the iterable is used and
    passed through ``safe_region`` (which does not filter to ``REGION_KEYS``).
    Returns ``DEFAULT_REGION`` (``"all"``) for ``None`` or empty input.

    Args:
        regions: Region iterable or a single region string.

    Returns:
        Sanitised primary region folder name.
    """
    if not regions:
        return DEFAULT_REGION
    if isinstance(regions, str):
        # Treat a bare string as one region, not an iterable of characters.
        return safe_region(regions)
    for region in regions:
        return safe_region(region)
    return DEFAULT_REGION


def as_datetime(selected_date: Any) -> datetime:
    """Coerce a date/date-string/None value to a ``datetime``.

    ``None`` and ``""`` become ``datetime.now()`` (local time, called at parse
    time); ``datetime`` values pass through unchanged; ``date`` values become
    midnight ``datetime``s; anything else is parsed by
    ``dateutil.parser.parse(str(selected_date))``.

    Args:
        selected_date: Date, ``datetime``, string, or ``None``.

    Returns:
        Parsed ``datetime``.

    Raises:
        ValueError: If a string cannot be parsed by ``dateutil``.
    """
    if selected_date is None or selected_date == "":
        return datetime.now()
    if isinstance(selected_date, datetime):
        return selected_date
    if isinstance(selected_date, date):
        return datetime(selected_date.year, selected_date.month, selected_date.day)
    return date_parser.parse(str(selected_date))


def task_date_label(task_id: int, selected_date: Any) -> str:
    """Return the date folder/file label owned by *task_id*.

    Tasks ``7``, ``8`` and ``9`` (NIAM family) use ``%d_%b_%Y`` (e.g.
    ``30_Dec_2026``); all other task IDs use ``%d-%b-%y`` (e.g. ``30-Dec-26``).

    Args:
        task_id: Task identifier.
        selected_date: Value accepted by :func:`as_datetime`.

    Returns:
        Formatted date label string.
    """
    parsed = as_datetime(selected_date)
    if task_id in (7, 8, 9):
        return parsed.strftime("%d_%b_%Y")
    return parsed.strftime("%d-%b-%y")


def format_env_path(
    env_name: str,
    date_label: str,
    region: Any = None,
    **extra: Any,
) -> Path:
    """Format one of the central path templates with named placeholders.

    Reads template text from ``os.getenv(env_name, "")`` and formats it with
    ``date=date_label``, ``region=safe_region(region)`` and any ``**extra``
    placeholders. When the environment variable is unset or empty, returns
    ``Path()`` (which stringifies to ``"."``), NOT an absolute download path;
    callers checking readiness should be aware of that contract.

    Args:
        env_name: Environment variable name holding the template.
        date_label: Value for ``{date}`` (already formatted).
        region: Raw region used for ``{region}`` (normalised via ``safe_region``).
        **extra: Additional named placeholders accepted by the template.

    Returns:
        Formatted ``Path``, or ``Path()`` when the environment variable is empty.

    Raises:
        KeyError: If the template references a placeholder not supplied here.
    """
    template = os.getenv(env_name, "")
    if not template:
        return Path()
    return Path(
        template.format(
            date=date_label,
            region=safe_region(region),
            **extra,
        )
    )


def user_output_dir(
    username: Any,
    task_id: int,
    selected_date: Any,
) -> Path:
    """Return the per-user download folder for one task (not created here)::

        HOST_DOWNLOAD_FOLDER/Users/<safe username>/<date label>/<Task-Name>/

    ``Task-Name`` comes from ``USER_TASK_FOLDER_NAMES`` (falling back to
    ``f"Task_{task_id}"`` for unlisted tasks) and ``<date label>`` from
    ``task_date_label``.

    Args:
        username: Username (sanitised via ``safe_user_name``).
        task_id: Task identifier.
        selected_date: Night date value.

    Returns:
        Full directory ``Path`` under ``settings.HOST_DOWNLOAD_FOLDER``.
    """
    folder_name = USER_TASK_FOLDER_NAMES.get(task_id, f"Task_{task_id}")
    return (
        Path(settings.HOST_DOWNLOAD_FOLDER)
        / "Users"
        / safe_user_name(username)
        / task_date_label(task_id, selected_date)
        / folder_name
    )


def consolidated_output_name(
    task_id: int,
    regions: Optional[Iterable[Any]],
) -> str:
    """Return the file name of the consolidated artefact for Download.

    Region suffix comes from ``regions_joined_with_and`` (e.g. ``north_and_west``
    or ``all``). Known tasks map to fixed base names: task 2
    ``CR_Hygiene_Checks_<suffix>.xlsx``, task 3 ``Plan_Files_Download_<suffix>.zip``,
    task 4 ``BPMS_CR_Hygiene_Checks_<suffix>.xlsx``, task 5
    ``MOP_Attachment_Approval_status_<suffix>.xlsx``. Other task IDs return
    ``task_<task_id>_<suffix>`` without a file extension.

    Args:
        task_id: Task identifier.
        regions: Selected regions used in the suffix.

    Returns:
        File name string (no directory component).
    """
    suffix = regions_joined_with_and(regions)
    if task_id == 2:
        return f"CR_Hygiene_Checks_{suffix}.xlsx"
    if task_id == 3:
        return f"Plan_Files_Download_{suffix}.zip"
    if task_id == 4:
        return f"BPMS_CR_Hygiene_Checks_{suffix}.xlsx"
    if task_id == 5:
        return f"MOP_Attachment_Approval_status_{suffix}.xlsx"
    return f"task_{task_id}_{suffix}"


def task_output_path(
    task_id: int,
    selected_date: Any,
    region: Any = None,
) -> Optional[Path]:
    """Return the expected artefact path for one task, night and region.

    - Task 1: ``PS_Core_Raw_Report_YYYY-MM-DD.csv`` inside
      ``RAW_REPORT_DOWNLOAD_FOLDER`` (note CSV date is ``%Y-%m-%d`` while the
      folder label is ``%d-%b-%y``).
    - Tasks 2, 4, 5: formatted path from their respective env var templates
      (``CR_HYGIENE_CHECKS_FILE``, ``BPMS_CR_HYGIENE_CHECKS_FILE``,
      ``MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE``).
    - Task 3: the region folder path from ``PLAN_FILES_DOWNLOAD_FOLDER`` (a
      directory containing per-CR folders, not a single file).
    - Task 9: ``niam_output_path_for(parsed, region=region_name)`` (imported
      lazily to avoid an import cycle).
    - Any other task ID (including 6): returns ``None``.

    Env-backed paths return ``Path()``-based relative paths when their env var
    is unset (see :func:`format_env_path`). The path is only computed, never
    created.

    Args:
        task_id: Task identifier.
        selected_date: Night date value accepted by ``as_datetime``.
        region: Region name (normalised via ``safe_region``; ``None`` -> ``"all"``).

    Returns:
        Expected ``Path``, or ``None`` for unsupported task IDs.
    """
    parsed = as_datetime(selected_date)
    date_label = task_date_label(task_id, parsed)
    region_name = safe_region(region)

    if task_id == 1:
        return (
            format_env_path(
                "RAW_REPORT_DOWNLOAD_FOLDER", date_label, region_name
            )
            / f"PS_Core_Raw_Report_{parsed.strftime('%Y-%m-%d')}.csv"
        )
    if task_id == 2:
        return format_env_path("CR_HYGIENE_CHECKS_FILE", date_label, region_name)
    if task_id == 3:
        # Task 3 produces a tree of per-CR folders under the region folder;
        # the zip is built on demand by the Download endpoint.
        return format_env_path("PLAN_FILES_DOWNLOAD_FOLDER", date_label, region_name)
    if task_id == 4:
        return format_env_path("BPMS_CR_HYGIENE_CHECKS_FILE", date_label, region_name)
    if task_id == 5:
        return format_env_path(
            "MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE", date_label, region_name
        )
    if task_id == 9:
        # Imported lazily so this module stays free of a dependency cycle.
        from .niam_paths import niam_output_path_for

        return niam_output_path_for(parsed, region=region_name)
    return None


def _region_output_exists(task_id: int, path: Optional[Path]) -> bool:
    """Return True when *path* exists in the form task *task_id* produces.

    Task 3 only requires the region directory to exist (it may legitimately
    contain zero CR subfolders); other tasks require an existing file.
    ``None`` paths always return False.
    """
    if path is None:
        return False
    if task_id == 3:
        # The task creates every selected region folder up front, so an empty
        # folder is a valid result for a region with no planned CRs. Requiring
        # a CR subfolder there hid the Download button for completed runs
        # whenever any selected region had zero CRs.
        return path.is_dir()
    return path.is_file()


def all_region_files_ready(
    task_id: int,
    selected_date: Any,
    regions: Optional[Iterable[Any]],
) -> bool:
    """Return True only when the artefact exists for *every* selected region (AND).

    Returns False when ``task_id`` is not in ``REGION_TASK_IDS`` or *regions*
    is empty/``None``. Checks existence only (never creates files).

    Args:
        task_id: Task identifier.
        selected_date: Night date value.
        regions: Iterable of selected regions to verify.

    Returns:
        True iff at least one region is given and all expected outputs exist.
    """
    if task_id not in REGION_TASK_IDS:
        return False
    if not regions:
        return False

    paths: List[Path] = []
    for region in regions:
        path = task_output_path(task_id, selected_date, region)
        if path is None:
            return False
        paths.append(path)
    return bool(paths) and all(
        _region_output_exists(task_id, path) for path in paths
    )


def publish_region_output(
    task_id: int,
    selected_date: Any,
    regions: Optional[Iterable[Any]],
    source: Any,
) -> Optional[str]:
    """Copy a completed artefact into every selected region folder.

    Only tasks 1 and 9 (``REGION_FANOUT_TASK_IDS``) use this: they write their
    artefact into the *primary* region folder while running.  Tasks 2, 3, 4
    and 5 write one artefact per selected region themselves, so their callers
    must not fan out a copy here (for those task IDs *source* is returned as a
    string unchanged, without checking that the file exists).

    For fan-out tasks, *source* must be an existing file (otherwise ``None``
    is returned). Each target parent directory is created with
    ``mkdir(parents=True, exist_ok=True)`` and ``shutil.copy2`` preserves
    metadata; targets that resolve to *source* are skipped. When *regions* is
    empty, ``[DEFAULT_REGION]`` (``["all"]``) is used.

    Args:
        task_id: Task identifier.
        selected_date: Night date value.
        regions: Selected regions to fan out to.
        source: Path of the produced source artefact.

    Returns:
        String path of the primary (first) region target when fan-out ran
        (falling back to ``str(source)`` if no target was computed), or
        ``str(source)`` unchanged for non-fan-out tasks, or ``None`` when
        *source* is falsy or missing for a fan-out task.
    """
    if not source:
        return None
    if task_id not in REGION_FANOUT_TASK_IDS:
        return str(source)
    src = Path(str(source))
    if not src.is_file():
        return None

    region_names = [safe_region(region) for region in (regions or [])]
    if not region_names:
        region_names = [DEFAULT_REGION]

    primary_path: Optional[Path] = None
    for index, region_name in enumerate(region_names):
        target = task_output_path(task_id, selected_date, region_name)
        if target is None:
            continue
        if index == 0:
            primary_path = target
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if src.resolve() == target.resolve():
                continue
        except OSError:
            pass
        shutil.copy2(src, target)

    return str(primary_path or src)
