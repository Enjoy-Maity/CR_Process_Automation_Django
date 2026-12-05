"""
Consolidated per-user downloads for the region-based tasks.

Tasks 2, 3, 4 and 5 write one artefact per selected region under
``HOST_DOWNLOAD_FOLDER/{date}/...``.  When the user clicks the Download
button, these helpers gather the selected region artefacts into a single
file/zip under ``HOST_DOWNLOAD_FOLDER/Users/<username>/<date>/<Task-Name>/``:

* task 2 -> CR_Hygiene_Checks_<regions and>.xlsx
  (worksheet ``Non_BPMS_CR_Hygiene_Checks``)
* task 4 -> BPMS_CR_Hygiene_Checks_<regions and>.xlsx
  (worksheet ``BPMS_CR_Hygiene_Checks``)
* task 5 -> MOP_Attachment_Approval_status_<regions and>.xlsx
* task 3 -> Plan_Files_Download_<regions and>.zip containing the CR folders
  of the selected region folders with their file hierarchy intact.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable, Optional
from zipfile import ZIP_DEFLATED, ZipFile

import pandas as pd

from .region_paths import (
    consolidated_output_name,
    task_output_path,
    user_output_dir,
)

# Worksheet name used inside each consolidated workbook.
CONSOLIDATED_SHEET_NAMES = {
    2: "Non_BPMS_CR_Hygiene_Checks",
    4: "BPMS_CR_Hygiene_Checks",
    5: "MOP Attachment and CR Approval",
}


def _concat_workbooks(
    task_id: int,
    selected_date: Any,
    regions: Iterable[Any],
    target: Path,
) -> bool:
    """Merge the per-region status files into one workbook at *target*."""
    sheet_name = CONSOLIDATED_SHEET_NAMES[task_id]
    frames = []
    missing = []
    for region in regions:
        source = task_output_path(task_id, selected_date, region)
        if source is None or not source.is_file():
            missing.append(str(region))
            continue
        frames.append(pd.read_excel(source, engine="openpyxl"))

    if missing:
        # Be strict: a consolidated file must contain every selected region.
        return False

    os.makedirs(os.path.dirname(str(target)), exist_ok=True)
    if frames:
        combined = pd.concat(frames, ignore_index=True)
    else:
        combined = pd.DataFrame()
    with pd.ExcelWriter(target, engine="openpyxl") as writer:
        combined.to_excel(writer, index=False, sheet_name=sheet_name)
    return True


def build_status_consolidated(
    task_id: int,
    selected_date: Any,
    regions: Iterable[Any],
    username: Any,
) -> Optional[Path]:
    """Build (or rebuild) the consolidated status workbook for tasks 2/4/5."""
    target = (
        user_output_dir(username, task_id, selected_date)
        / consolidated_output_name(task_id, regions)
    )
    if not _concat_workbooks(task_id, selected_date, regions, target):
        return None
    return target


def build_plan_files_zip(
    selected_date: Any,
    regions: Iterable[Any],
    username: Any,
) -> Optional[Path]:
    """
    Build (or rebuild) the consolidated plan-files zip for task 3.

    The zip contains the ``{CR}_{CR_Circle}`` folder trees found directly
    inside the selected region folders, with their hierarchy intact.
    """
    target = (
        user_output_dir(username, 3, selected_date)
        / consolidated_output_name(3, regions)
    )
    region_folders = []
    for region in regions:
        path = task_output_path(3, selected_date, region)
        if path is None or not path.is_dir():
            return None
        region_folders.append(path)

    os.makedirs(os.path.dirname(str(target)), exist_ok=True)
    if target.exists():
        try:
            target.unlink()
        except OSError:
            return None

    added = 0
    try:
        with ZipFile(target, "w", ZIP_DEFLATED) as archive:
            for region_folder in region_folders:
                for cr_folder in sorted(region_folder.iterdir()):
                    if not cr_folder.is_dir():
                        continue
                    for root, dirs, files in os.walk(cr_folder):
                        dirs.sort()
                        files.sort()
                        for name in dirs:
                            dir_path = Path(root) / name
                            arc = os.path.relpath(dir_path, cr_folder.parent)
                            archive.write(dir_path, arcname=arc + "/")
                        for name in files:
                            file_path = Path(root) / name
                            arc = os.path.relpath(file_path, cr_folder.parent)
                            archive.write(file_path, arcname=arc)
                    added += 1
    except Exception:
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        raise

    if added == 0:
        return None
    return target


def build_consolidated_output(
    task_id: int,
    selected_date: Any,
    regions: Iterable[Any],
    username: Any,
) -> Optional[Path]:
    """Route to the right consolidation builder for a region task."""
    if task_id == 3:
        return build_plan_files_zip(selected_date, regions, username)
    if task_id in CONSOLIDATED_SHEET_NAMES:
        return build_status_consolidated(task_id, selected_date, regions, username)
    return None
