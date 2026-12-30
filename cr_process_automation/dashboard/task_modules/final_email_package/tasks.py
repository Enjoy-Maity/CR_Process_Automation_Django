"""Final Email Package (task 6).

Exports the selected night's **planned** ``SelectedDateTable`` rows using only
the columns of the planning sheet template. Copy-on-write metadata
(``version``, ``is_active``, ``parent_reference_id``) is never part of the
export because only ``PLANNING_SHEET_COLUMNS`` mapped through
``PL_TO_DB_COLUMNS_MAPPING`` are selected.

The package is written outside the region hierarchy::

    HOST_DOWNLOAD_FOLDER/<dd-b-yy>/Final_Package_Preparation/
        Final_Package_<d-Mon-yyyy>.xlsx

Inputs:
    ``selected_date`` (night date string, ``date`` or ``datetime``; CRs execute
    ``night + 1 day``) and active ``SelectedDateTable`` rows on the
    ``default`` database for that execution date whose ``Planning Status``
    strips and lowercases to ``"planned"``. Column set and order come from
    ``settings.PLANNING_SHEET_COLUMNS`` filtered to keys of
    ``settings.PL_TO_DB_COLUMNS_MAPPING``. ``request``, ``user_email``,
    ``user_name`` and ``regions`` are accepted by ``run_task`` for interface
    compatibility but do not filter the export (single shared package per
    night). No Playwright, ITSM or NIAM sessions are used.

Outputs (files written):
    ``Final_Package_<d-Mon-yyyy>.xlsx`` on sheet ``Final Email Package`` at
    ``package_output_path(selected_date)`` (shared per night outside user and
    region folders). Styled with blue ``4472C4`` header / white bold centred
    wrapped text, thin borders, wrapped body cells, red ``FF0000`` fill with
    bold black font on empty cells of ``RED_WHEN_EMPTY_COLUMNS`` (columns in
    ``NO_EMPTY_RULE_COLUMNS`` are not in that red list), autosized widths
    (10..60) and frozen header row ``A2``. Timezone-aware datetimes are written
    as naive wall-clock values in ``settings.TIME_ZONE``. After ``run_task``
    returns, ``views._runner`` copies ``download_name`` into the private
    per-user run folder (``task_runtime.isolate_output``, since task 6 is not
    in ``REGION_TASK_IDS``).

Side effects:
    Creates the package parent directory and writes (replaces) the shared
    workbook under a ``file_lock``; appends timestamped messages to
    ``GLOBAL_LOGS`` and mutates ``runtime["download_ready"]`` and
    ``runtime["total_crs"]``. Does not write ``runtime["status"]`` itself (the
    outer task runner sets it from the returned ``status`` or ``"Failed"`` on
    exception).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List

import dateutil.parser as dp
import pandas as pd
from django.conf import settings
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from dashboard.utils.file_locks import file_lock
from dashboard.utils.planning_sheet_formatting import (
    NO_EMPTY_RULE_COLUMNS,
    RED_WHEN_EMPTY_COLUMNS,
    highlight_empty_cells,
)

PACKAGE_FOLDER_NAME = "Final_Package_Preparation"
PACKAGE_FILE_PREFIX = "Final_Package"
PACKAGE_SHEET_NAME = "Final Email Package"

_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_THIN = Side(style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_MAX_WIDTH = 60.0
_MIN_WIDTH = 10.0
_WIDTH_SAMPLE_ROWS = 300


def _night_datetime(selected_date) -> datetime:
    """The picked night date as a datetime (never the execution date).

    Returns ``datetime.now()`` (local time at call) when ``selected_date`` is
    falsy, passes ``datetime`` instances through unchanged, and otherwise parses
    ``str(selected_date)`` with ``dateutil.parser.parse`` (``date`` objects become
    midnight datetimes via their ISO string).

    Args:
        selected_date: None, string, ``date`` or ``datetime``.

    Returns:
        datetime: Night date as a datetime.

    Raises:
        ValueError: If a non-empty string cannot be parsed by ``dateutil``.
    """
    if not selected_date:
        return datetime.now()
    if isinstance(selected_date, datetime):
        return selected_date
    return dp.parse(str(selected_date))


def execution_date_for(selected_date) -> date:
    """CRs execute the day after the selected night.

    Returns ``(_night_datetime(selected_date) + timedelta(days=1)).date()``,
    which is the ``SelectedDateTable.execution_date`` value queried by the task.

    Args:
        selected_date: Night date value accepted by ``_night_datetime``.

    Returns:
        date: Execution date (night date + 1 calendar day).
    """
    return (_night_datetime(selected_date) + timedelta(days=1)).date()


def planning_columns() -> List[tuple]:
    """(planning-sheet label, SelectedDateTable field) pairs, in sheet order.

    Reads ``settings.PLANNING_SHEET_COLUMNS`` in order and keeps labels present
    in ``settings.PL_TO_DB_COLUMNS_MAPPING``, mapping each label to its database
    field name. Copy-on-write fields never appear in the planning column list and
    are therefore excluded from exports.

    Returns:
        List[tuple]: ``(label, field_name)`` pairs in planning-sheet order.
    """
    mapping = settings.PL_TO_DB_COLUMNS_MAPPING
    return [
        (label, mapping[label])
        for label in settings.PLANNING_SHEET_COLUMNS
        if label in mapping
    ]


def package_file_name(selected_date) -> str:
    """``Final_Package_9-Dec-2026.xlsx`` (no zero padding on the day).

    Formats ``f"{PACKAGE_FILE_PREFIX}_{night.day}-{night.strftime('%b-%Y')}.xlsx"``
    using ``_night_datetime(selected_date)``. Month abbreviation follows the
    process locale (English ``Dec`` in the default C/English locale).

    Args:
        selected_date: Night date value accepted by ``_night_datetime``.

    Returns:
        str: Workbook file name only (no directory component).
    """
    night = _night_datetime(selected_date)
    return f"{PACKAGE_FILE_PREFIX}_{night.day}-{night.strftime('%b-%Y')}.xlsx"


def package_output_path(selected_date) -> Path:
    """Shared package path, outside any region folder.

    Builds ``Path(settings.HOST_DOWNLOAD_FOLDER) / night.strftime("%d-%b-%y") /
    PACKAGE_FOLDER_NAME / package_file_name(selected_date)`` (where
    ``PACKAGE_FOLDER_NAME`` is ``"Final_Package_Preparation"``). All users
    exporting the same night share this path and serialise via ``file_lock``.
    Directory is not created here.

    Args:
        selected_date: Night date value accepted by ``_night_datetime``.

    Returns:
        Path: Full target workbook path (not created).
    """
    date_label = _night_datetime(selected_date).strftime("%d-%b-%y")
    return (
        Path(settings.HOST_DOWNLOAD_FOLDER)
        / date_label
        / PACKAGE_FOLDER_NAME
        / package_file_name(selected_date)
    )


def selected_date_dataframe(execution_date) -> pd.DataFrame:
    """Planned SelectedDateTable rows for the execution date, planning columns only.

    Queries ``SelectedDateTable`` on ``"default"`` with ``execution_date`` and
    ``is_active=True``, ordered by ``("sno", "cr_no", "id")``, selecting only the
    mapped database fields from ``planning_columns()``. Builds a DataFrame with
    those field columns, renames fields to planning-sheet labels and reorders to
    label order (so an empty result still carries all planning label columns).
    When ``"Planning Status"`` is among the selected columns, keeps rows whose
    stripped, lower-cased value is ``"planned"`` and resets the index.

    Args:
        execution_date: CR execution date (``date`` or ``datetime``) to filter by.

    Returns:
        pd.DataFrame: Planned rows in planning-sheet column order.

    Raises:
        Exception: Database query errors propagate.
    """
    from dashboard.models import SelectedDateTable

    columns = planning_columns()
    fields = [field for _, field in columns]
    rows = list(
        SelectedDateTable.objects.using("default")
        .filter(execution_date=execution_date, is_active=True)
        .order_by("sno", "cr_no", "id")
        .values(*fields)
    )
    df = pd.DataFrame(rows, columns=fields)
    df = df.rename(columns={field: label for label, field in columns})
    df = df[[label for label, _ in columns]]

    # Only planned CRs belong in the final package. Normalise the value so
    # "Planned", " planned " and "PLANNED" all match.
    if "Planning Status" in df.columns:
        planned = (
            df["Planning Status"]
            .astype(str)
            .str.strip()
            .str.lower()
            .eq("planned")
        )
        df = df.loc[planned].reset_index(drop=True)
    return df


def _naive_excel_datetimes(df: pd.DataFrame) -> pd.DataFrame:
    """Render tz-aware datetimes as naive local wall clock for Excel.

    Mutates and returns ``df``. For each column it first checks (via ``.map``)
    whether any value is a ``datetime`` with non-None ``tzinfo``; only such columns
    are converted with ``pd.to_datetime(..., errors="coerce")``, timezone-shifted
    to ``settings.TIME_ZONE`` and made naive (``tz_localize(None)``). Other columns
    are left untouched. ``NaT`` values write as empty Excel cells.

    Args:
        df: DataFrame to normalise in place.

    Returns:
        pd.DataFrame: The same ``df`` object after datetime normalisation.
    """
    for column in df.columns:
        # openpyxl rejects tz-aware datetimes; only touch columns that contain them.
        has_aware = df[column].map(
            lambda value: isinstance(value, datetime) and value.tzinfo is not None
        ).any()
        if not has_aware:
            continue
        series = pd.to_datetime(df[column], errors="coerce")
        if getattr(series.dt, "tz", None) is not None:
            series = series.dt.tz_convert(settings.TIME_ZONE).dt.tz_localize(None)
        df[column] = series
    return df


def _autosize_columns(worksheet, df: pd.DataFrame) -> None:
    """Set worksheet column widths from headers and a sample of data values.

    For each column position ``0..df.shape[1]-1``, measures the longest single
    line (splitting values on newlines) among the header and up to the first
    ``_WIDTH_SAMPLE_ROWS`` (300) rows, skips None/``""`` values and sets the
    column width to ``min(max(_MIN_WIDTH, longest + 2), _MAX_WIDTH)`` (10..60
    characters).

    Args:
        worksheet: openpyxl worksheet whose ``column_dimensions`` are updated.
        df: DataFrame whose headers and values align with worksheet columns.

    Returns:
        None.
    """
    for index in range(df.shape[1]):
        longest = len(str(df.columns[index]))
        for value in df.iloc[:, index].head(_WIDTH_SAMPLE_ROWS):
            if value is None or value == "":
                continue
            text = str(value)
            if text:
                longest = max(longest, max(len(line) for line in text.splitlines()))
        worksheet.column_dimensions[get_column_letter(index + 1)].width = min(
            max(_MIN_WIDTH, longest + 2), _MAX_WIDTH
        )


def _style_worksheet(worksheet, df: pd.DataFrame) -> None:
    """Reference look: blue header, borders, wrapped text, red empty cells.

    Styles row 1 cells with solid ``4472C4`` fill, bold white font, centred
    horizontal/vertical wrapped alignment and thin ``BFBFBF`` borders. Applies
    thin borders and top-aligned wrapped alignment to all body cells in
    ``2..worksheet.max_row`` across ``df`` columns, then calls
    ``highlight_empty_cells(worksheet, df.columns, RED_WHEN_EMPTY_COLUMNS)``
    (only columns listed in ``RED_WHEN_EMPTY_COLUMNS`` get ``FF0000`` fill and
    bold black font when empty; ``NO_EMPTY_RULE_COLUMNS`` are excluded by not
    appearing in that list). Finishes with ``_autosize_columns`` and
    ``freeze_panes = "A2"``.

    Args:
        worksheet: openpyxl worksheet already populated by ``df.to_excel``.
        df: Source DataFrame aligned positionally with worksheet columns.

    Returns:
        None.
    """
    for cell in worksheet[1]:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )
        cell.border = _BORDER

    for row_index in range(2, worksheet.max_row + 1):
        for column_index, column_name in enumerate(df.columns, start=1):
            cell = worksheet.cell(row=row_index, column=column_index)
            cell.border = _BORDER
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    highlight_empty_cells(worksheet, df.columns, RED_WHEN_EMPTY_COLUMNS)
    _autosize_columns(worksheet, df)
    worksheet.freeze_panes = "A2"


def run_task(
    request,
    task,
    runtime,
    GLOBAL_LOGS=None,
    timestamp_fn=None,
    selected_date=None,
    user_email=None,
    user_name=None,
    regions=None,
):
    """Build the final package workbook for the selected night (task 6).

    Full flow:
        1. Uses ``GLOBAL_LOGS`` when provided (else new list) and ``timestamp_fn``
           (default ``lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S")``),
           and sets ``runtime["download_ready"] = False``. Does not touch
           ``pwd_event`` / ``otp_event`` and does not require ITSM/NIAM login.
        2. Computes ``execution_date = execution_date_for(selected_date)``
           (night + 1 day), logs night/execution dates and loads planned rows via
           ``selected_date_dataframe(execution_date)`` (``SelectedDateTable`` on
           ``default`` filtered to active, ``Planning Status == "planned"``,
           planning columns only), converting timezone-aware datetimes with
           ``_naive_excel_datetimes``. Sets ``runtime["total_crs"] = len(df)``.
        3. When ``df`` is empty, logs and returns ``Completed`` with
           ``download_ready=False`` without creating or modifying any workbook
           (a stale workbook from an earlier run for the same night is left on
           disk but not returned in ``download_name``).
        4. Otherwise creates parent directories of ``package_output_path`` and,
           under ``file_lock(output_path)``, writes ``df`` to sheet
           ``"Final Email Package"`` via pandas/openpyxl and applies
           ``_style_worksheet``. Logs the file name and returns the result dict.

    Playwright / ITSM / NIAM usage:
        None. Pure database read plus openpyxl workbook write.

    Runtime status values:
        Never assigns ``runtime["status"]``. The outer ``views.start_task``
        ``_runner`` sets ``runtime["status"] = result.get("status", "Completed")``
        (``"Completed"`` here) on normal return and ``"Failed"`` if an exception
        propagates. Because task 6 is not in ``region_paths.REGION_TASK_IDS``, the
        runner calls ``task_runtime.isolate_output(runtime, download_name)`` to
        copy the workbook into the private run folder ``MEDIA_ROOT/task_runs/
        <run_key>/`` and sets ``runtime["download_name"]`` to that isolated copy
        (only when ``isolated`` is truthy; ``download_ready`` becomes
        ``result["download_ready"] and runtime.get("download_name")``).

    Args:
        request: Django request (accepted for runner signature; unused).
        task: Task dict (accepted for runner signature; unused here).
        runtime: Mutable runtime dict (updated with ``download_ready`` and
            ``total_crs``; must be a dict).
        GLOBAL_LOGS: Optional log list appended in place (new list when None).
        timestamp_fn: Optional zero-argument timestamp callable.
        selected_date: Night date (string, ``date`` or ``datetime``; defaults to
            current datetime when falsy).
        user_email: Unused (accepted for runner signature).
        user_name: Unused (accepted for runner signature).
        regions: Unused (accepted for runner signature; task 6 is shared per night).

    Returns:
        dict: Empty-data case ``{"status": "Completed", "download_ready": False,
            "message": "No planned CRs found for the night of <YYYY-MM-DD>."}``
            (no ``download_name`` or ``counts`` key). Non-empty case
            ``{"status": "Completed", "download_ready": True, "download_name":
            str(output_path), "message": ..., "counts": {"total_crs": len(df)}}``.

    Raises:
        ValueError: If a string ``selected_date`` cannot be parsed by ``dateutil``.
        TimeoutError: If ``file_lock`` cannot acquire the package lock in time.
        OSError: If the workbook cannot be written (e.g. open in Excel).
        Exception: Database errors from ``SelectedDateTable`` queries propagate.
    """
    GLOBAL_LOGS = GLOBAL_LOGS if GLOBAL_LOGS is not None else []
    timestamp_fn = timestamp_fn or (
        lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    )
    runtime["download_ready"] = False

    execution_date = execution_date_for(selected_date)
    GLOBAL_LOGS.append(
        f"Final Email Package: night {_night_datetime(selected_date).date()} "
        f"-> execution {execution_date} ---- {timestamp_fn()}"
    )

    df = _naive_excel_datetimes(selected_date_dataframe(execution_date))
    runtime["total_crs"] = int(df.shape[0])

    if df.empty:
        message = (
            "No planned CRs found for the night of "
            f"{_night_datetime(selected_date).date()}."
        )
        GLOBAL_LOGS.append(f"Final Email Package: {message} ---- {timestamp_fn()}")
        return {
            "status": "Completed",
            "download_ready": False,
            "message": message,
        }

    output_path = package_output_path(selected_date)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # Package path is shared across users for the night; serialise writers.
    with file_lock(output_path):
        with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name=PACKAGE_SHEET_NAME)
            _style_worksheet(writer.sheets[PACKAGE_SHEET_NAME], df)

    message = (
        f"Final email package prepared with {len(df)} planned CR(s): "
        f"{output_path.name}"
    )
    GLOBAL_LOGS.append(f"Final Email Package: {message} ---- {timestamp_fn()}")
    return {
        "status": "Completed",
        "download_ready": True,
        "download_name": str(output_path),
        "message": message,
        "counts": {"total_crs": len(df)},
    }
