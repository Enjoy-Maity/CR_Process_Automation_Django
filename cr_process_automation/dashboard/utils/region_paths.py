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
    """Return a filesystem-safe, lowercase region folder name."""
    if region is None:
        return DEFAULT_REGION
    text = str(region).strip().lower()
    if not text:
        return DEFAULT_REGION
    text = re.sub(r"[^a-z0-9_-]+", "_", text).strip("_")
    return text or DEFAULT_REGION


def safe_user_name(username: Any = None) -> str:
    """Return a filesystem-safe folder name for a logged-in user."""
    if username is None:
        return "unknown_user"
    text = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(username).strip()).strip("_.")
    return text or "unknown_user"


def selected_region_names(regions: Optional[Iterable[Any]]) -> List[str]:
    """Normalise the selected regions to unique, lowercase folder names."""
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
    """'north', 'west' -> 'north_and_west' for consolidated file names."""
    names = selected_region_names(regions)
    return "_and_".join(names) if names else "all"


def primary_region(regions: Optional[Iterable[Any]]) -> str:
    """Region a task writes first when the run has one or more regions."""
    if not regions:
        return DEFAULT_REGION
    if isinstance(regions, str):
        return safe_region(regions)
    for region in regions:
        return safe_region(region)
    return DEFAULT_REGION


def as_datetime(selected_date: Any) -> datetime:
    if selected_date is None or selected_date == "":
        return datetime.now()
    if isinstance(selected_date, datetime):
        return selected_date
    if isinstance(selected_date, date):
        return datetime(selected_date.year, selected_date.month, selected_date.day)
    return date_parser.parse(str(selected_date))


def task_date_label(task_id: int, selected_date: Any) -> str:
    """Date folder name owned by *task_id*."""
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
    """Format one of the central path templates with named placeholders."""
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
    """
    Per-user download folder for one task::

        HOST_DOWNLOAD_FOLDER/Users/<username>/<dd-b-yy>/<Task-Name>/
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
    """File name of the consolidated artefact for the Download button."""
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
    """Expected artefact path for one task, night and region."""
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
    """True only when the artefact exists for *every* selected region (AND)."""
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
    must not fan out a copy here.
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
