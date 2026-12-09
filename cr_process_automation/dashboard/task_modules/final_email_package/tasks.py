"""Final Email Package (task 6).

Exports the selected night's **planned** ``SelectedDateTable`` rows using only
the columns of the planning sheet template. Copy-on-write metadata
(``version``, ``is_active``, ``parent_reference_id``) is never part of the
export because only ``PLANNING_SHEET_COLUMNS`` mapped through
``PL_TO_DB_COLUMNS_MAPPING`` are selected.

The package is written outside the region hierarchy::

    HOST_DOWNLOAD_FOLDER/<dd-b-yy>/Final_Package_Preparation/Final_Package.xlsx
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List

import dateutil.parser as dp
import pandas as pd
from django.conf import settings

from dashboard.utils.file_locks import file_lock

PACKAGE_FOLDER_NAME = "Final_Package_Preparation"
PACKAGE_FILE_NAME = "Final_Package.xlsx"
PACKAGE_SHEET_NAME = "Final Email Package"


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


def package_output_path(selected_date) -> Path:
    """Shared package path, outside any region folder."""
    date_label = _night_datetime(selected_date).strftime("%d-%b-%y")
    return (
        Path(settings.HOST_DOWNLOAD_FOLDER)
        / date_label
        / PACKAGE_FOLDER_NAME
        / PACKAGE_FILE_NAME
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
            "No CRs found for the night of "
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

    message = (
        f"Final email package prepared with {len(df)} CR(s): "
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
