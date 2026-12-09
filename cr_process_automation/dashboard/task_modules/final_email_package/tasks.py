"""Final Email Package (task 6).

Exports the selected night's **planned** ``SelectedDateTable`` rows using only
the columns of the planning sheet template. Copy-on-write metadata
(``version``, ``is_active``, ``parent_reference_id``) is never part of the
export because only ``PLANNING_SHEET_COLUMNS`` mapped through
``PL_TO_DB_COLUMNS_MAPPING`` are selected.

The package is written outside the region hierarchy::

    HOST_DOWNLOAD_FOLDER/<dd-b-yy>/Final_Package_Preparation/
        Final_Package_<d-Mon-yyyy>.xlsx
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

PACKAGE_FOLDER_NAME = "Final_Package_Preparation"
PACKAGE_FILE_PREFIX = "Final_Package"
PACKAGE_SHEET_NAME = "Final Email Package"

# Columns whose blank / whitespace / "NA" cells are flagged red.
RED_WHEN_EMPTY_COLUMNS = [
    "S.No.",
    "MS/Project",
    "Execution Date",
    "Maintainence Window",
    "CR No",
    "Priority",
    "Risk",
    "Region",
    "Circle",
    "Node Details",
    "Node Count",
    "Activity Description",
    "BPMS CR (Yes/No)",
    "Planning Status",
    "Activity Executor",
    "Auditor Name",
    "Technical Validator",
    "Service Affecting",
    "Impact",
    "Test Cases",
    "KPI SPOC (Night)",
    "KPI SPOC (Morning)",
    "Inter-Domain Activity",
    "Inter-Domain KPI Required",
    "Activity Type",
    "Vendor",
    "Protocol",
    "Execution Type",
    "Team",
    "Scheduled Start Date+",
    "Scheduled End Date+",
]

# Columns that are never coloured, even when empty.
NO_EMPTY_RULE_COLUMNS = [
    "Activity Status",
    "Reason For Rollback/Cancel",
    "KPI Name",
    "Inter-Domain Measuring KPIs",
    "CLI Availability",
    "NIAM Ticket Required (Yes/No)",
    "NIAM Node Type",
    "Additional Info",
]

_RED_WHEN_EMPTY = set(RED_WHEN_EMPTY_COLUMNS)
_EMPTY_MARKERS = {"na", "n/a"}

_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_EMPTY_FILL = PatternFill("solid", fgColor="FF0000")
_EMPTY_FONT = Font(bold=True, color="000000")
_THIN = Side(style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_MAX_WIDTH = 60.0
_MIN_WIDTH = 10.0
_WIDTH_SAMPLE_ROWS = 300


def _night_datetime(selected_date) -> datetime:
    """The picked night date as a datetime (never the execution date)."""
    if not selected_date:
        return datetime.now()
    if isinstance(selected_date, datetime):
        return selected_date
    return dp.parse(str(selected_date))


def execution_date_for(selected_date) -> date:
    """CRs execute the day after the selected night."""
    return (_night_datetime(selected_date) + timedelta(days=1)).date()


def planning_columns() -> List[tuple]:
    """(planning-sheet label, SelectedDateTable field) pairs, in sheet order."""
    mapping = settings.PL_TO_DB_COLUMNS_MAPPING
    return [
        (label, mapping[label])
        for label in settings.PLANNING_SHEET_COLUMNS
        if label in mapping
    ]


def package_file_name(selected_date) -> str:
    """``Final_Package_9-Dec-2026.xlsx`` (no zero padding on the day)."""
    night = _night_datetime(selected_date)
    return f"{PACKAGE_FILE_PREFIX}_{night.day}-{night.strftime('%b-%Y')}.xlsx"


def package_output_path(selected_date) -> Path:
    """Shared package path, outside any region folder."""
    date_label = _night_datetime(selected_date).strftime("%d-%b-%y")
    return (
        Path(settings.HOST_DOWNLOAD_FOLDER)
        / date_label
        / PACKAGE_FOLDER_NAME
        / package_file_name(selected_date)
    )


def selected_date_dataframe(execution_date) -> pd.DataFrame:
    """Planned SelectedDateTable rows for the execution date, planning columns only."""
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
    """Render tz-aware datetimes as naive local wall clock for Excel."""
    for column in df.columns:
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


def _is_empty(value) -> bool:
    """Blank, whitespace-only, NaN/NaT, or NA/N/A."""
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return not text or text.casefold() in _EMPTY_MARKERS


def _autosize_columns(worksheet, df: pd.DataFrame) -> None:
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
    """Reference look: blue header, borders, wrapped text, red empty cells."""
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
            if column_name in _RED_WHEN_EMPTY and _is_empty(cell.value):
                cell.fill = _EMPTY_FILL
                cell.font = _EMPTY_FONT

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
    """Build the final package workbook for the selected night."""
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
