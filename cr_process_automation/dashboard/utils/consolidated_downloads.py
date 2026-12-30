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

Targets live under ``user_output_dir(username, task_id, selected_date)``
(``HOST_DOWNLOAD_FOLDER/Users/<safe_username>/<date label>/<Task-Name>/``) and
are rebuilt/overwritten on each Download click. Per-region source files on
disk are only read, never modified.

Imported by ``dashboard.views`` (Download endpoints) and tested in
``Tests.dashboard.test_dashboard``.
"""

from __future__ import annotations

import os
from copy import copy
from pathlib import Path
from typing import Any, Iterable, Optional
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook, load_workbook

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


def _load_sheet(path: Path, sheet_name: str):
    """Open *path* and return ``(workbook, worksheet)`` for *sheet_name*.

    Uses ``load_workbook`` with default options (formulas kept as formulas so
    workbook styling survives; ``data_only`` is False). If *sheet_name* is not
    present in ``workbook.sheetnames``, falls back to ``workbook.active``.
    The caller owns the returned workbook and must close it.

    Args:
        path: Path to an existing ``.xlsx`` workbook.
        sheet_name: Preferred worksheet title.

    Returns:
        Tuple ``(workbook, worksheet)``.
    """
    workbook = load_workbook(str(path))
    if sheet_name in workbook.sheetnames:
        worksheet = workbook[sheet_name]
    else:
        worksheet = workbook.active
    return workbook, worksheet


def _trim_trailing_empty_rows(worksheet) -> None:
    """Delete trailing rows below row 1 whose cells all have ``value is None``.

    Never deletes row 1 (the header row). Cells containing empty strings or
    whitespace count as non-``None`` and stop the trim. Modifies *worksheet*
    in place.
    """
    last_row = worksheet.max_row
    while last_row > 1 and all(
        cell.value is None for cell in worksheet[last_row]
    ):
        last_row -= 1
    if last_row < worksheet.max_row:
        worksheet.delete_rows(last_row + 1, worksheet.max_row - last_row)


def _append_rows(target_sheet, source_sheet) -> None:
    """Append *source_sheet*'s data rows (without its header) to *target_sheet*.

    Values, cell styles (fonts, fills, borders, alignment, number formats) and
    row heights are copied, so a region's merged file keeps the look of its
    per-region source workbook. Iterates source rows ``2..max_row`` across
    ``source_sheet.max_column``; rows whose cells are all ``None`` are skipped
    (blank cells from ``openpyxl`` are ``None``, so trailing formatting-only
    rows can still be skipped). Appending starts at ``target_sheet.max_row + 1``
    and does not copy merged-cell ranges from subsequent sources.

    Args:
        target_sheet: Destination worksheet modified in place.
        source_sheet: Source worksheet (header at row 1 skipped).

    Returns:
        None.
    """
    target_row = target_sheet.max_row + 1
    for source_row in source_sheet.iter_rows(
        min_row=2,
        max_row=source_sheet.max_row,
        max_col=source_sheet.max_column,
    ):
        if all(cell.value is None for cell in source_row):
            continue
        for cell in source_row:
            new_cell = target_sheet.cell(
                row=target_row, column=cell.column, value=cell.value
            )
            if cell.has_style:
                # Copy the style objects, not cell._style: that is a set of
                # indices into the *source* workbook's style tables and would
                # point at unrelated styles in the merged workbook.
                new_cell.font = copy(cell.font)
                new_cell.fill = copy(cell.fill)
                new_cell.border = copy(cell.border)
                new_cell.alignment = copy(cell.alignment)
                new_cell.protection = copy(cell.protection)
                new_cell.number_format = cell.number_format
        source_height = source_sheet.row_dimensions[source_row[0].row].height
        if source_height:
            target_sheet.row_dimensions[target_row].height = source_height
        target_row += 1


def _concat_workbooks(
    task_id: int,
    selected_date: Any,
    regions: Iterable[Any],
    target: Path,
) -> bool:
    """Merge the per-region status files into one workbook at *target*.

    The first region's worksheet is used as the base so its header styling,
    column widths and merged cells survive; later regions contribute their
    rows with their own cell formatting copied across.

    Resolves each region with ``task_output_path(task_id, selected_date, region)``
    (for tasks 2/4/5 these are workbook file paths). If any region has a
    ``None`` or missing file path, returns False immediately WITHOUT touching
    ``target`` (an existing file at *target* from an earlier download is left
    intact). The base worksheet is renamed to ``CONSOLIDATED_SHEET_NAMES[task_id]``
    and has trailing all-``None`` rows trimmed. When *regions* is empty, an
    empty single-sheet workbook with that title is written. Workbooks other
    than the base workbook are closed after appending; the base workbook is
    closed in ``finally`` after saving to ``target``. Source files on disk are
    not modified (``save`` writes to ``target``).

    Args:
        task_id: Task identifier in ``CONSOLIDATED_SHEET_NAMES`` (2, 4, 5).
        selected_date: Night date value.
        regions: Iterable of selected region names.
        target: Destination workbook path (parent directories created).

    Returns:
        True on successful save; False when any selected region file is missing.

    Raises:
        KeyError: If *task_id* is not in ``CONSOLIDATED_SHEET_NAMES``.
        OSError: On filesystem errors creating directories or saving ``target``
            (openpyxl parse errors from corrupt inputs also propagate).
    """
    sheet_name = CONSOLIDATED_SHEET_NAMES[task_id]
    sources = []
    missing = []
    for region in regions:
        source = task_output_path(task_id, selected_date, region)
        if source is None or not source.is_file():
            missing.append(str(region))
            continue
        sources.append(source)

    if missing:
        # Be strict: a consolidated file must contain every selected region.
        return False

    os.makedirs(os.path.dirname(str(target)), exist_ok=True)

    merged = None
    merged_sheet = None
    try:
        for source in sources:
            workbook, worksheet = _load_sheet(source, sheet_name)
            if merged is None:
                merged, merged_sheet = workbook, worksheet
                merged_sheet.title = sheet_name
                _trim_trailing_empty_rows(merged_sheet)
                continue
            try:
                _append_rows(merged_sheet, worksheet)
            finally:
                workbook.close()

        if merged is None:
            merged = Workbook()
            merged_sheet = merged.active
            merged_sheet.title = sheet_name

        merged.save(str(target))
    finally:
        if merged is not None:
            merged.close()
    return True


def build_status_consolidated(
    task_id: int,
    selected_date: Any,
    regions: Iterable[Any],
    username: Any,
) -> Optional[Path]:
    """Build (or rebuild) the consolidated status workbook for tasks 2/4/5.

    Target path is ``user_output_dir(username, task_id, selected_date) /
    consolidated_output_name(task_id, regions)`` and is overwritten on a
    successful merge via ``_concat_workbooks``.

    Args:
        task_id: One of 2, 4 or 5 (keys of ``CONSOLIDATED_SHEET_NAMES``).
        selected_date: Night date value.
        regions: Selected regions whose workbooks are merged.
        username: Username scoping the output directory.

    Returns:
        Path to the consolidated workbook, or ``None`` when any selected
        region's workbook is missing (an existing target is then left as-is).
    """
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
    """Build (or rebuild) the consolidated plan-files zip for task 3.

    The zip contains the ``{CR}_{CR_Circle}`` folder trees found directly
    inside the selected region folders, with their hierarchy intact.

    Archive member names are relative to each region folder (so entries start
    with ``<subfolder>/...``, with no region prefix). Every immediate
    subdirectory of a region folder is included (loose files directly in the
    region folder are skipped), with directory entries written explicitly and
    subdirectory/file names sorted for deterministic ordering. An empty zip
    (valid region folders with no CR subfolders) is still returned. Any
    exception during zip writing deletes the partial target (best-effort) and
    is re-raised.

    Args:
        selected_date: Night date value.
        regions: Selected regions whose plan-file folders are zipped.
        username: Username scoping the output directory.

    Returns:
        Path to the created zip, or ``None`` when any selected region folder
        is missing/not a directory (checked before removing any old zip) or
        when an existing target zip cannot be unlinked.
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
    except Exception:
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        raise

    # The zip may be empty (a night with no planned CRs): the region folders
    # exist, so hand it back rather than an error. A visible Download button
    # then always produces a file.
    return target


def build_consolidated_output(
    task_id: int,
    selected_date: Any,
    regions: Iterable[Any],
    username: Any,
) -> Optional[Path]:
    """Route to the right consolidation builder for a region task.

    Task 3 calls ``build_plan_files_zip``; tasks 2, 4 and 5 (keys of
    ``CONSOLIDATED_SHEET_NAMES``) call ``build_status_consolidated``; any other
    ``task_id`` returns ``None`` without touching the filesystem.

    Args:
        task_id: Task identifier.
        selected_date: Night date value.
        regions: Selected regions to consolidate.
        username: Username owning the per-user output folder.

    Returns:
        Path to the built artefact, or ``None`` when unsupported or when a
        required per-region source is missing.
    """
    if task_id == 3:
        return build_plan_files_zip(selected_date, regions, username)
    if task_id in CONSOLIDATED_SHEET_NAMES:
        return build_status_consolidated(task_id, selected_date, regions, username)
    return None
