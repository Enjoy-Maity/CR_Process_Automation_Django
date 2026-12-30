"""Automation Task 1: "RAW Report to Template".

Orchestrates downloading the nightly ITSM RAW report CSV via Playwright,
converting qualifying CR rows into the standard planning-sheet workbook,
and synchronising the planning rows into the master database.

Inputs:
    - ITSM (BMC Remedy) via Playwright: CRs with ``Scheduled Start Date+`` on
      or after ``selected_date`` 20:00 and ``Scheduled End Date+`` on or before
      the next day 08:00 for coordinator groups ``SRF-Packet Core CM Delhi`` or
      ``SRF-VAS CM Delhi``. The downloaded CSV is read back from disk.
    - CSV fields such as ``Change ID*+``, ``Status*``, ``Summary*``,
      ``Priority``, ``Impact*``, ``Region``, ``Site Group``, ``Custom_Field*``
      and schedule columns. The previous planning workbook is not read as
      input; it is overwritten.

Outputs:
    - Raw report CSV ``PS_Core_Raw_Report_YYYY-MM-DD.csv`` under
      ``RAW_REPORT_DOWNLOAD_FOLDER`` (``{date}`` is the ``dd-Mon-yy`` label) in
      the primary region folder; the dashboard runner fans this CSV out to the
      remaining selected region folders.
    - ``Standard_Planning_Sheet.xlsx`` (``PLANNING_SHEET_WORKBOOK_NAME``, sheet
      ``Planning_Sheet``) under ``PLANNING_SHEET_DOWNLOAD_FOLDER`` in the
      primary region, copied by ``run_task`` into every other selected region
      folder. Only written when filtered CR rows exist.
    - Active ``MasterCRDatabase`` and ``CRWiseStatus`` rows on the ``default``
      database for execution date ``selected_date + 1`` day, maintained via
      Copy-on-Write (CoW) versioning.

Side effects:
    - Launches headed Chromium, logs in to ITSM (password/OTP prompts through
      ``runtime``), downloads the CSV, logs out, and closes Playwright handles.
    - Creates directories, overwrites CSV/XLSX files, creates advisory lock
      files via ``file_lock``, and deactivates/inserts database rows inside
      atomic transactions on ``default``.
    - Mutates ``runtime`` status/auth/download flags and appends to log lists.
"""

import os
import shutil
import uuid
import platform
import ctypes
import traceback
import numpy as np
import charset_normalizer as cn
import pandas as pd
from datetime import datetime, timedelta
from django.core.management import call_command
from django.utils import timezone
# from celery import shared_task
from playwright.sync_api import sync_playwright
from dashboard.views import _timestamp
from dashboard.task_modules.dependencies.extra_dependencies import CustomThread
import dashboard.task_modules.dependencies.playwright_common_methods_ as pcm
from dashboard.task_modules.dependencies.extra_dependencies import _ts_or_none
from typing import List, AnyStr
from pandas import DataFrame
from os import PathLike
import dateutil.parser as dp
from django.db import transaction
# from django.core.cache import cache
from dashboard.models import MasterCRDatabase, CRWiseStatus, SelectedDateTable
from dashboard.utils.file_locks import file_lock
from dashboard.utils.region_paths import (
    format_env_path,
    primary_region,
    selected_region_names,
    task_date_label,
)

def check_admin_status():
    """Return True when the current process has Windows administrator rights.

    Queries the Windows Shell API ``IsUserAnAdmin`` via ``ctypes``. On any
    failure (including non-Windows platforms without ``windll``) returns
    False instead of raising.

    Returns:
        bool: True if running elevated on Windows, otherwise False.
    """
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False

def common_paths_for_browser_method():
    """Find an installed Chrome or Brave executable path for the current user.

    Selects candidate install locations based on ``check_admin_status()``:
    system-wide ``Program Files`` Chrome paths first when elevated, then
    per-user ``AppData/Local`` Chrome/Brave paths. Returns the first
    candidate that exists on disk.

    Returns:
        str | None: Absolute path to an existing browser executable, or
        None if none of the candidates exist.
    """
    admin_paths = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expanduser("~/AppData/Local/BraveSoftware/Brave-Browser/Application/brave.exe"),
    ]

    user_paths = [
        os.path.expanduser(r"~\AppData\Local\Google\Chrome\Application\chrome.exe"),
        os.path.expanduser("~/AppData/Local/BraveSoftware/Brave-Browser/Application/brave.exe"),
    ]

    # Elevated processes prefer system-wide browser installs; others use per-user paths.
    paths = admin_paths if check_admin_status() else user_paths

    for path in paths:
        if os.path.exists(path):
            return path
    return None


def encoding_fetcher(csv_file: str) -> str:
    """Detect the character encoding of a CSV file using charset_normalizer.

    Args:
        csv_file: Path to the CSV file to inspect.

    Returns:
        str: Best-guess encoding name reported by ``charset_normalizer``.

    Raises:
        OSError: If the file cannot be opened or read.
        AttributeError: If ``best()`` returns None and has no ``encoding``.
    """
    return cn.from_path(csv_file).best().encoding


def chrome_path_returner() -> str:
    """Return a local Chrome/Brave executable path on Windows only.

    Delegates to ``common_paths_for_browser_method`` on Windows and returns
    None on other platforms. Note that ``run_task`` does not call this
    helper; Playwright sessions use ``pcm`` browser resolution.

    Returns:
        str | None: Browser executable path on Windows, else None.
    """
    if platform.system() == "Windows":
        return common_paths_for_browser_method()
    return None


def raw_report_to_planning_sheet_converter(
    raw_report_file_content: DataFrame, workbook: str | PathLike, logs:List[AnyStr], runtime:dict, selected_date=None, user_name: str = "") -> None:
    
    """Build the planning-sheet workbook from filtered raw report rows.

    Sets ``runtime["status"]`` to ``"Creating Planning Sheet"``, parses
    ``Scheduled Start Date+`` with format ``%m/%d/%Y %I:%M:%S %p``, and maps
    raw report columns into the planning template columns (S.No., CR No,
    Execution Date = ``selected_date`` + 1 day as ``%d-%m-%Y``, maintenance
    window ``HH:MM:SS - HH:MM:SS``, Priority, Risk from ``Impact*``, Region,
    Circle from ``Site Group``, Node Count from ``Custom_Field2``,
    Activity Description from ``Summary*``, Vendor from ``Custom_Field10``,
    Team, Scheduled Start/End dates, etc.). Also fills
    ``Technical Validator`` with ``user_name`` and adds blank
    ``NIAM Ticket Required (Yes/No)``, ``NIAM Node Type`` and
    ``Additional Info`` columns.

    Region labels containing Upper North/North/South/West/East Region are
    normalised to ``North``/``South``/``West``/``East``. Coordinator groups
    ``SRF-Packet Core CM Delhi`` and ``SRF-VAS CM Delhi`` become ``PS-CORE``
    and ``VAS``. ``BPMS CR (Yes/No)`` is ``"Yes"`` when ``Summary*`` contains
    the case-sensitive substring ``"BPMS"``, otherwise ``"No"``.

    Writes the result to sheet ``Planning_Sheet`` with ``index=False``
    using ``openpyxl`` in ``mode="w"``, replacing the entire workbook.

    Args:
        raw_report_file_content: Filtered raw report ``DataFrame``.
        workbook: Destination ``.xlsx`` file path.
        logs: Mutable log list; exception details are appended here.
        runtime: Shared task runtime dict; ``status`` is updated.
        selected_date: Base night date string parseable by ``dateutil``.
        user_name: Value written into the ``Technical Validator`` column.

    Returns:
        list: The same ``logs`` list. Despite the ``-> None`` annotation,
        the function returns ``logs`` on normal completion.

    Raises:
        Exception: Logs traceback into ``logs`` and re-raises any error
            (such as missing columns, unparseable dates, or Excel write
            failures) so callers fail visibly.
    """
    runtime["status"] = "Creating Planning Sheet"
    try:
        raw_report_file_content["Scheduled Start Date+"] = pd.to_datetime(
            raw_report_file_content["Scheduled Start Date+"],
            format="%m/%d/%Y %I:%M:%S %p",
        )

        new_temp_df = pd.DataFrame()
        new_temp_df.insert(loc=0, column="S.No.", value="")
        new_temp_df.insert(loc=1, column="MS/Project", value="")
        new_temp_df.insert(loc=2, column="Execution Date", value="")
        new_temp_df.insert(loc=3, column="Maintainence Window", value="")
        new_temp_df.insert(loc=4, column="CR No", value="")
        new_temp_df.insert(loc=5, column="Priority", value="")
        new_temp_df.insert(loc=6, column="Risk", value="")
        new_temp_df.insert(loc=7, column="Region", value="")
        new_temp_df.insert(loc=8, column="Circle", value="")
        new_temp_df.insert(loc=9, column="Node Details", value="")
        new_temp_df.insert(loc=10, column="Node Count", value="")
        new_temp_df.insert(loc=11, column="Activity Description", value="")
        new_temp_df.insert(loc=12, column="BPMS CR (Yes/No)", value="")
        new_temp_df.insert(loc=13, column="Planning Status", value="")
        new_temp_df.insert(loc=14, column="Activity Executor", value="")
        new_temp_df.insert(loc=15, column="Auditor Name", value="")
        new_temp_df.insert(loc=16, column="Activity Status", value="")
        new_temp_df.insert(loc=17, column="Reason For Rollback/Cancel", value="")
        new_temp_df.insert(loc=18, column="Technical Validator", value="")
        new_temp_df.insert(loc=19, column="Service Affecting", value="")
        new_temp_df.insert(loc=20, column="Impact", value="")
        new_temp_df.insert(loc=21, column="Test Cases", value="")
        new_temp_df.insert(loc=22, column="KPI Name", value="")   
        new_temp_df.insert(loc=23, column="KPI SPOC (Night)", value="")
        new_temp_df.insert(loc=24, column="KPI SPOC (Morning)", value="")
        new_temp_df.insert(loc=25, column="Inter-Domain Activity", value="")
        new_temp_df.insert(loc=26, column="Inter-Domain KPI Required", value="")
        new_temp_df.insert(loc=27, column="Inter-Domain Measuring KPIs", value="")
        new_temp_df.insert(loc=28, column="Activity Type", value="")
        new_temp_df.insert(loc=29, column="Vendor", value="")
        new_temp_df.insert(loc=30, column="Protocol", value="")
        new_temp_df.insert(loc=31, column="Execution Type", value="")
        new_temp_df.insert(loc=32, column="CLI Availability", value="")
        new_temp_df.insert(loc=33, column="Team", value="")
        new_temp_df.insert(loc=34, column="Scheduled Start Date+", value="")
        new_temp_df.insert(loc=35, column="Scheduled End Date+", value="")

        temp_df = raw_report_file_content.copy()

        new_temp_df["CR No"] = temp_df.loc[:, "Change ID*+"]

        new_temp_df["S.No."] = range(1, len(new_temp_df) + 1)
        
        selected_date = dp.parse(selected_date)           
        # Execution Date is the calendar day after selected_date (the night window start).
        new_temp_df["Execution Date"] = (selected_date + timedelta(days=1)).strftime("%d-%m-%Y")


        new_temp_df["Maintainence Window"] = (
            pd.to_datetime(temp_df["Scheduled Start Date+"]).dt.strftime(
                "%H:%M:%S"
            )
            + " - " 
            + pd.to_datetime(temp_df["Scheduled End Date+"]).dt.strftime(
                "%H:%M:%S"
            )
        )
        new_temp_df["MS/Project"] = "MS"
        new_temp_df["Priority"] = temp_df.loc[:, "Priority"]
        new_temp_df["Risk"] = temp_df.loc[:, "Impact*"]
        new_temp_df["Region"] = temp_df.loc[:, "Region"]
        # Collapse ITSM region labels onto the short region keys used downstream.
        new_temp_df.loc[new_temp_df["Region"].fillna("").str.contains("Upper North Region", case=False, na=False), "Region"] = "North"
        new_temp_df.loc[new_temp_df["Region"].fillna("").str.contains("North Region", case=False, na=False), "Region"] = "North"
        new_temp_df.loc[new_temp_df["Region"].fillna("").str.contains("South Region", case=False, na=False), "Region"] = "South"
        new_temp_df.loc[new_temp_df["Region"].fillna("").str.contains("West Region", case=False, na=False), "Region"] = "West"
        new_temp_df.loc[new_temp_df["Region"].fillna("").str.contains("East Region", case=False, na=False), "Region"] = "East"

        new_temp_df["Circle"] = temp_df.loc[:, "Site Group"]
        new_temp_df["Node Count"] = temp_df.loc[:, "Custom_Field2"]

        new_temp_df["Activity Description"] = temp_df.loc[:, "Summary*"]
        new_temp_df["Service Affecting"] = temp_df.loc[:, "Service Affecting"]

        new_temp_df["Inter-Domain Activity"] = temp_df.loc[:, "Custom_Field13"]
        new_temp_df["Inter-Domain KPI Required"] = temp_df.loc[:, "Custom_Field14"]
        new_temp_df["Inter-Domain Measuring KPIs"] = temp_df.loc[:, "Custom_Field15"]

        new_temp_df["Vendor"] = temp_df.loc[:, "Custom_Field10"]

        new_temp_df["Team"] = temp_df.loc[:, "Coordinator Group*+"]
        # Map ITSM coordinator group names to internal team labels.
        new_temp_df.loc[new_temp_df["Team"].str.contains("SRF-Packet Core CM Delhi"), "Team"] = "PS-CORE"
        new_temp_df.loc[new_temp_df["Team"].str.contains("SRF-VAS CM Delhi"), "Team"] = "VAS"

        new_temp_df["Activity Type"] = temp_df.loc[:, "Operational Categorization Tier 3"]
        new_temp_df["Scheduled Start Date+"] = temp_df.loc[:, "Scheduled Start Date+"]
        new_temp_df["Scheduled End Date+"] = temp_df.loc[:, "Scheduled End Date+"]

        # Case-sensitive substring match on Summary; startswith is redundant with contains.
        new_temp_df["BPMS CR (Yes/No)"] = np.where(
                                                temp_df["Summary*"].str.startswith("BPMS", na=False) |
                                                temp_df["Summary*"].str.contains("BPMS", na=False),
                                                "Yes",
                                                "No"
                                                )
                                                
        new_temp_df["Technical Validator"] = str(user_name)
        new_temp_df["NIAM Ticket Required (Yes/No)"] = ""
        new_temp_df["NIAM Node Type"] = ""
        new_temp_df["Additional Info"] = ""
        
        # mode='w' replaces the whole workbook, discarding prior sheets or manual edits.
        writer = pd.ExcelWriter(workbook, engine="openpyxl", mode="w")
        
        new_temp_df.to_excel(writer, sheet_name="Planning_Sheet", index=False)
        writer.close()
        del writer

    except Exception as e:
        logs.append(
            (   
                f"Exception: {e.__class__.__name__}\n"
                f"{traceback.format_exc()}\n"
                f"{e}"
            )
        )

        raise

    return logs

def _clean_nan_like_values(df: DataFrame) -> DataFrame:
    """Return a copy of a DataFrame with null-like tokens normalised to ``""``.

    Replaces ``None``/``pd.isna`` values with ``""``, and replaces string
    values whose stripped lowercase form is a common missing-value token
    (``nan``, ``na``, ``n/a``, ``n.a.``, ``n.a``, ``none``, ``null``,
    ``nat``, ``-``, ``--``, ``<na>``) with ``""``. Other strings are
    stripped of surrounding whitespace; non-string non-null values pass
    through unchanged.

    Args:
        df: Input ``DataFrame`` to clean (not mutated in place).

    Returns:
        DataFrame: Cleaned copy with the same shape and columns.
    """
    cleaned_df = df.copy()

    # String tokens treated as missing values after stripping and lowercasing.
    nan_like_tokens = {
        "nan", "na", "n/a", "n.a.", "n.a", "none", "null", "nat",
        "-", "--", "<na>", "NaN", "None", "NULL"
    }

    def _clean_value(value):
        """Clean one scalar value according to ``_clean_nan_like_values`` rules.

        Args:
            value: Any cell value.

        Returns:
            Empty string for null/null-like values, stripped string for text,
            or the original value for non-string non-null values.
        """
        if value is None:
            return ""
        if pd.isna(value):
            return ""
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.lower() in nan_like_tokens:
                return ""
            return stripped
        return value

    for col in cleaned_df.columns:
        cleaned_df[col] = cleaned_df[col].apply(_clean_value)

    return cleaned_df

# def _prepare_master_fields_from_planning_sheet(planning_df: DataFrame) -> DataFrame:
#     column_map = {
#         "S.No.": "sno", "MS/Project": "ms_project", "Execution Date": "execution_date",
#         "Maintainence Window": "maintenance_window", "CR No": "cr_no", "Priority": "priority",
#         "Risk": "risk", "Region": "region", "Circle": "circle", "Node Details": "node_details",
#         "Node Count": "node_count", "Activity Description": "activity_description",
#         "BPMS CR (Yes/No)": "bpms_cr_yes_no", "Planning Status": "planning_status",
#         "Activity Executor": "activity_executor", "Auditor Name": "auditor_name",
#         "Activity Status": "activity_status", "Reason For Rollback/Cancel": "reason_for_rollback_cancel",
#         "Technical Validator": "technical_validator", "Service Affecting": "service_affecting",
#         "Impact": "impact", "Test Cases": "test_cases", "KPI Name": "kpi_name",
#         "KPI SPOC (Night)": "kpi_spoc_night", "KPI SPOC (Morning)": "kpi_spoc_morning",
#         "Inter-Domain Activity": "inter_domain_activity",
#         "Inter-Domain KPI Required": "inter_domain_kpi_required",
#         "Inter-Domain Measuring KPIs": "inter_domain_measuring_kpis",
#         "Activity Type": "activity_type", "Vendor": "vendor", "Protocol": "protocol",
#         "Execution Type": "execution_type", "CLI Availability": "cli_availability", "Team": "team",
#         "Scheduled Start Date+": "scheduled_start_date", "Scheduled End Date+": "scheduled_end_date",
#         "NIAM Ticket Required (Yes/No)": "niam_ticket_required", "NIAM Node Type": "niam_node_type",
#         "Additional Info": "additional_info",
#     }

#     df = planning_df.rename(columns=column_map)
#     df = df[[c for c in column_map.values() if c in df.columns]].copy()
#     df = _clean_nan_like_values(df)

#     df["cr_no"] = df["cr_no"].fillna("").replace("nan", "").replace("NaN", "")
#     df["cr_no"] = df["cr_no"].astype(str).str.strip()

#     df["execution_date"] = pd.to_datetime(df["execution_date"], format="%d-%m-%Y", errors="coerce").dt.date
#     df["scheduled_start_date"] = pd.to_datetime(df.get("scheduled_start_date"), errors="coerce")
#     df["scheduled_end_date"] = pd.to_datetime(df.get("scheduled_end_date"), errors="coerce")
#     df["sno"] = pd.to_numeric(df.get("sno"), errors="coerce")
#     df["node_count"] = pd.to_numeric(df.get("node_count"), errors="coerce")

#     df = df.drop_duplicates(subset=["cr_no"]).reset_index(drop=True)

#     return df


def _localize_series(series: pd.Series) -> pd.Series:
    """
    Convert a datetime Series to timezone-aware values in Django's current
    timezone (Asia/Kolkata) so that saving with USE_TZ=True does NOT shift
    the wall-clock time.

    - Parses to datetime (coerce invalid -> NaT)
    - If naive: localize to current tz (treat CSV values as local wall-clock)
    - If already aware: convert to current tz

    Args:
        series: Datetime-like ``pd.Series`` to convert.

    Returns:
        pd.Series: Timezone-aware timestamps in the current timezone.
            Unparseable values become ``NaT``; ambiguous naive times
            become ``NaT`` and nonexistent times shift forward.
    """
    current_tz = timezone.get_current_timezone()

    parsed = pd.to_datetime(series, errors="coerce")

    # Series-level tz info; None means all naive
    if getattr(parsed.dt, "tz", None) is None:
        # Naive -> localize. ambiguous/nonexistent handled gracefully.
        parsed = parsed.dt.tz_localize(
            current_tz,
            ambiguous="NaT",
            nonexistent="shift_forward",
        )
    else:
        # Already aware -> convert to current tz
        parsed = parsed.dt.tz_convert(current_tz)

    return parsed


def _prepare_master_fields_from_planning_sheet(planning_df: DataFrame) -> DataFrame:
    """Map planning-sheet columns to model field names and coerce types.

    Renames columns using ``column_map`` (covering planning fields plus
    NIAM and ``Additional Info`` fields), keeps only mapped columns present
    in the input, applies ``_clean_nan_like_values``, and normalises
    ``cr_no`` to stripped strings with ``"nan"``/``"NaN"`` turned into
    ``""``. Parses ``execution_date`` with ``%d-%m-%Y`` (coercing errors to
    NaT), converts ``scheduled_start_date`` and ``scheduled_end_date`` to
    timezone-aware local datetimes via ``_localize_series``, and coerces
    ``sno`` and ``node_count`` to numeric. Finally drops duplicate
    ``cr_no`` values keeping the first occurrence.

    Args:
        planning_df: DataFrame read from the ``Planning_Sheet`` worksheet.

    Returns:
        DataFrame: Deduplicated, model-shaped DataFrame with reset index.

    Raises:
        KeyError: If required columns such as ``CR No`` or ``Execution Date``
            are missing from ``planning_df``.
    """
    column_map = {
        "S.No.": "sno", "MS/Project": "ms_project", "Execution Date": "execution_date",
        "Maintainence Window": "maintenance_window", "CR No": "cr_no", "Priority": "priority",
        "Risk": "risk", "Region": "region", "Circle": "circle", "Node Details": "node_details",
        "Node Count": "node_count", "Activity Description": "activity_description",
        "BPMS CR (Yes/No)": "bpms_cr_yes_no", "Planning Status": "planning_status",
        "Activity Executor": "activity_executor", "Auditor Name": "auditor_name",
        "Activity Status": "activity_status", "Reason For Rollback/Cancel": "reason_for_rollback_cancel",
        "Technical Validator": "technical_validator", "Service Affecting": "service_affecting",
        "Impact": "impact", "Test Cases": "test_cases", "KPI Name": "kpi_name",
        "KPI SPOC (Night)": "kpi_spoc_night", "KPI SPOC (Morning)": "kpi_spoc_morning",
        "Inter-Domain Activity": "inter_domain_activity",
        "Inter-Domain KPI Required": "inter_domain_kpi_required",
        "Inter-Domain Measuring KPIs": "inter_domain_measuring_kpis",
        "Activity Type": "activity_type", "Vendor": "vendor", "Protocol": "protocol",
        "Execution Type": "execution_type", "CLI Availability": "cli_availability", "Team": "team",
        "Scheduled Start Date+": "scheduled_start_date", "Scheduled End Date+": "scheduled_end_date",
        "NIAM Ticket Required (Yes/No)": "niam_ticket_required", "NIAM Node Type": "niam_node_type",
        "Additional Info": "additional_info",
    }

    df = planning_df.rename(columns=column_map)
    df = df[[c for c in column_map.values() if c in df.columns]].copy()
    df = _clean_nan_like_values(df)

    df["cr_no"] = df["cr_no"].fillna("").replace("nan", "").replace("NaN", "")
    df["cr_no"] = df["cr_no"].astype(str).str.strip()

    # execution_date is a pure date (no tz concern)
    df["execution_date"] = pd.to_datetime(df["execution_date"], format="%d-%m-%Y", errors="coerce").dt.date

    # Timezone-aware datetimes so Django (USE_TZ=True) stores the exact wall-clock time
    df["scheduled_start_date"] = _localize_series(df.get("scheduled_start_date"))
    df["scheduled_end_date"] = _localize_series(df.get("scheduled_end_date"))

    df["sno"] = pd.to_numeric(df.get("sno"), errors="coerce")
    df["node_count"] = pd.to_numeric(df.get("node_count"), errors="coerce")

    df = df.drop_duplicates(subset=["cr_no"]).reset_index(drop=True)

    return df


def sync_cr_databases(planning_workbook_df: DataFrame, logs: List[AnyStr], runtime: dict) -> List[AnyStr]:
    """Synchronise planning rows into ``MasterCRDatabase`` and ``CRWiseStatus``.

    Sets ``runtime["status"]`` to ``"Syncing CR Databases"`` and maps
    ``planning_workbook_df`` via ``_prepare_master_fields_from_planning_sheet``.
    Rows are grouped by non-null ``execution_date``; when no execution
    dates exist, appends a log message and returns ``logs`` immediately.

    For each execution date, runs one ``transaction.atomic(using='default')``
    block and locks active rows with ``select_for_update()`` on ``default``:

    - Existing active ``MasterCRDatabase`` row for ``cr_no``: deactivates
      the old master row and matching active ``CRWiseStatus`` row
      (``is_active=False``), then inserts a new active master version with
      ``version = old.version + 1`` and ``parent_reference_id = old.pk``,
      and a new active ``CRWiseStatus`` row with incremented version (or 1
      if none existed) and status fields reset to ``"Pending"``. Increments
      ``total_updated_cow``.
    - No active master row: inserts brand-new active master and status
      rows with ``version=1`` and ``"Pending"`` statuses. Increments
      ``total_inserted``.

    Writes only to the ``default`` (master) database; replica sync hooks
    (Celery ``sync_replica_task`` / ``sync_replica`` command) are commented
    out and not invoked.

    Args:
        planning_workbook_df: Planning sheet data read from Excel.
        logs: Mutable log list receiving summary and exception messages.
        runtime: Shared runtime dict whose ``status`` is updated.

    Returns:
        list: The mutated ``logs`` list including inserted/updated counts.

    Raises:
        Exception: On DB or mapping failure, appends traceback to ``logs``,
            sets ``runtime["status"] = "Failed"``, and re-raises. Also
            surfaces missing ``CR No``/``Execution Date`` as ``KeyError``.
    """
    runtime["status"] = "Syncing CR Databases"
    try:
        mapped_df = _prepare_master_fields_from_planning_sheet(planning_workbook_df)
        print(f"Mapped dataframe: {mapped_df}")

        total_inserted = 0
        total_updated_cow = 0

        # Group rows by execution date so each date syncs in one atomic block.
        unique_exec_dates = sorted(mapped_df["execution_date"].dropna().unique())
        print(f"Unique Execution Date: {unique_exec_dates}")

        if not unique_exec_dates:
            logs.append("No execution dates found; nothing to sync.")
            return logs

        last_index = len(unique_exec_dates) - 1
        # one sync_id to track the whole run
        # sync_id = str(uuid.uuid4())
        # cache_key = f'replica_sync_{sync_id}_status'
        # cache.set(cache_key, 'in_progress', None)

        # Iterate through the dates and rows to apply CoW insertions manually targeting master DB ('default')
        for exec_date in unique_exec_dates:
            date_group_df = mapped_df[mapped_df["execution_date"] == exec_date]

            # Explicitly wrap transaction on the master database connection
            with transaction.atomic(using='default'):
                for row in date_group_df.itertuples(index=False):
                    cr_number = str(row.cr_no)

                    # Explicitly use .using('default') for queries during write/sync phases
                    # Lock the active rows so two concurrent runs serialize on
                    # this CR and cannot both deactivate + insert a new version.
                    active_master = MasterCRDatabase.objects.using('default').select_for_update().filter(cr_no=cr_number, is_active=True).first()
                    active_status = CRWiseStatus.objects.using('default').select_for_update().filter(cr_no=cr_number, is_active=True).first()

                    if active_master:
                        # 1. Deactivate old records on master database
                        MasterCRDatabase.objects.using('default').filter(pk=active_master.pk).update(
                            is_active=False, updated_at=timezone.now()
                        )
                        if active_status:
                            CRWiseStatus.objects.using('default').filter(pk=active_status.pk).update(is_active=False)

                        # 2. Insert new CoW versions explicitly into master database
                        MasterCRDatabase.objects.using('default').create(
                            sno=row.sno if pd.notna(row.sno) else None,
                            ms_project=row.ms_project, execution_date=row.execution_date,
                            maintenance_window=row.maintenance_window, cr_no=row.cr_no, priority=row.priority,
                            risk=row.risk, region=row.region, circle=row.circle, node_details=row.node_details,
                            node_count=row.node_count if pd.notna(row.node_count) else None,
                            activity_description=row.activity_description, bpms_cr_yes_no=row.bpms_cr_yes_no,
                            planning_status=row.planning_status, activity_executor=row.activity_executor,
                            auditor_name=row.auditor_name, activity_status=row.activity_status,
                            reason_for_rollback_cancel=row.reason_for_rollback_cancel,
                            technical_validator=row.technical_validator, service_affecting=row.service_affecting,
                            impact=row.impact, test_cases=row.test_cases, kpi_name=row.kpi_name,
                            kpi_spoc_night=row.kpi_spoc_night, kpi_spoc_morning=row.kpi_spoc_morning,
                            inter_domain_activity=row.inter_domain_activity,
                            inter_domain_kpi_required=row.inter_domain_kpi_required,
                            inter_domain_measuring_kpis=row.inter_domain_measuring_kpis,
                            activity_type=row.activity_type, vendor=row.vendor, protocol=row.protocol,
                            execution_type=row.execution_type, cli_availability=row.cli_availability, team=row.team,
                            scheduled_start_date=_ts_or_none(row.scheduled_start_date),
                            scheduled_end_date=_ts_or_none(row.scheduled_end_date),
                            niam_ticket_required=row.niam_ticket_required, niam_node_type=row.niam_node_type,
                            additional_info=row.additional_info,
                            # CoW Fields
                            is_active=True,
                            version=active_master.version + 1,
                            parent_reference_id=active_master.pk
                        )

                        CRWiseStatus.objects.using('default').create(
                            sno=row.sno if pd.notna(row.sno) else None,
                            execution_date=row.execution_date, maintenance_window=row.maintenance_window,
                            cr_no=row.cr_no, risk=row.risk, activity_description=row.activity_description,
                            bpms_cr_yes_no=row.bpms_cr_yes_no, circle=row.circle, region=row.region,
                            technical_validator=row.technical_validator,
                            CR_Hygiene_Checks="Pending", Install_Test_Plan_Downloads="Pending",
                            MOP_Attachment="Pending", CR_Approvals="Pending",
                            # CoW Fields
                            is_active=True,
                            version=(active_status.version + 1) if active_status else 1,
                            parent_reference_id=active_status.pk if active_status else None
                        )
                        total_updated_cow += 1

                    else:
                        # 3. Handle brand new insertions explicitly on master database
                        MasterCRDatabase.objects.using('default').create(
                            sno=row.sno if pd.notna(row.sno) else None,
                            ms_project=row.ms_project, execution_date=row.execution_date,
                            maintenance_window=row.maintenance_window, cr_no=row.cr_no, priority=row.priority,
                            risk=row.risk, region=row.region, circle=row.circle, node_details=row.node_details,
                            node_count=row.node_count if pd.notna(row.node_count) else None,
                            activity_description=row.activity_description, bpms_cr_yes_no=row.bpms_cr_yes_no,
                            planning_status=row.planning_status, activity_executor=row.activity_executor,
                            auditor_name=row.auditor_name, activity_status=row.activity_status,
                            reason_for_rollback_cancel=row.reason_for_rollback_cancel,
                            technical_validator=row.technical_validator, service_affecting=row.service_affecting,
                            impact=row.impact, test_cases=row.test_cases, kpi_name=row.kpi_name,
                            kpi_spoc_night=row.kpi_spoc_night, kpi_spoc_morning=row.kpi_spoc_morning,
                            inter_domain_activity=row.inter_domain_activity,
                            inter_domain_kpi_required=row.inter_domain_kpi_required,
                            inter_domain_measuring_kpis=row.inter_domain_measuring_kpis,
                            activity_type=row.activity_type, vendor=row.vendor, protocol=row.protocol,
                            execution_type=row.execution_type, cli_availability=row.cli_availability, team=row.team,
                            scheduled_start_date=_ts_or_none(row.scheduled_start_date),
                            scheduled_end_date=_ts_or_none(row.scheduled_end_date),
                            niam_ticket_required=row.niam_ticket_required, niam_node_type=row.niam_node_type,
                            additional_info=row.additional_info,
                            is_active=True,
                            version=1
                        )

                        CRWiseStatus.objects.using('default').create(
                            sno=row.sno if pd.notna(row.sno) else None,
                            execution_date=row.execution_date, maintenance_window=row.maintenance_window,
                            cr_no=row.cr_no, risk=row.risk, activity_description=row.activity_description,
                            bpms_cr_yes_no=row.bpms_cr_yes_no, circle=row.circle, region=row.region,
                            technical_validator=row.technical_validator,
                            CR_Hygiene_Checks="Pending", Install_Test_Plan_Downloads="Pending",
                            MOP_Attachment="Pending", CR_Approvals="Pending",
                            is_active=True,
                            version=1
                        )
                        total_inserted += 1

                # Register the replica sync to run only after the DB transaction commits
                # transaction.on_commit(lambda: sync_replica_task(), using='default')

        logs.append(f"Sync complete: {total_inserted} new CR(s) inserted, {total_updated_cow} existing CR(s) updated to new versions.")

    except Exception as e:
        # cache.set(f'replica_sync_{sync_id}_status', 'failed', None)
        logs.append(f"Exception: {e.__class__.__name__}\n{traceback.format_exc()}\n{e}")
        runtime["status"] = "Failed"
        raise

    return logs


# @shared_task(bind=True)
# def sync_replica_task(self):
# def sync_replica_task():
#     # self.update_state(state='RUNNING')
#     # sync_id = self.request.id
#     try:
#         call_command('sync_replica')
#         # cache.set(f'replica_sync_{sync_id}_status', 'complete', None)
#     except Exception as e:
#         # cache.set(f'replica_sync_{sync_id}_status', 'failed', None)
#         raise


def run_task(
    request, 
    task, 
    runtime, 
    GLOBAL_LOGS=None, 
    timestamp_fn=None, 
    selected_date=None, 
    user_email=None, 
    user_name=None, 
    regions=None
):
    """Execute Task 1 ("RAW Report to Template") end to end.

    Flow:
        1. Normalises ``GLOBAL_LOGS``/``timestamp_fn``, sets
           ``runtime["status"] = "Running"`` and ``download_ready = False``,
           and resets password/OTP prompt values without replacing the
           ``Event`` objects created by ``make_runtime()``.
        2. Inside ``with sync_playwright()`` calls ``pcm.itsm_logger`` to
           launch Chromium (headed), authenticate to ITSM using
           ``user_email`` and ``runtime`` password/OTP prompts, and save
           storage state. Calls ``pcm.raw_report_downloader`` to download
           ``PS_Core_Raw_Report_YYYY-MM-DD.csv`` into
           ``RAW_REPORT_DOWNLOAD_FOLDER`` for ``primary_region(regions)``
           (query window 20:00 on ``selected_date`` to 08:00 next day for
           the two SRF coordinator groups). Logs out via ``pcm.itsm_logout``
           when a page exists, and closes page/context/browser and stops
           Playwright in ``finally`` (cleanup errors suppressed).
        3. Early failure exit: if ``raw_report_downloader`` set
           ``runtime["status"] == "No CRs found"`` (no CSV produced), logs
           a message, sets ``runtime["status"] = "Failed"`` and returns a
           ``"Failed"`` result dict.
        4. Detects CSV encoding on a ``CustomThread`` and reads it with
           pandas, filtering ``Status*`` to rows containing (case-insensitive
           regex) ``Request For Authorization``, ``Scheduled For Approval``
           or ``Request For Change``. (An earlier RFA-only assignment is
           immediately overwritten.)
        5. If filtered rows exist: under ``file_lock(planning_workbook)``
           writes ``Standard_Planning_Sheet.xlsx`` via
           ``raw_report_to_planning_sheet_converter`` (``runtime["status"]``
           becomes ``"Creating Planning Sheet"``), reads it back with
           ``pd.read_excel``, and calls ``sync_cr_databases``
           (``runtime["status"]`` becomes ``"Syncing CR Databases"``).
           Then copies the finished primary planning workbook into every
           other ``selected_region_names(regions)`` folder under each
           target's ``file_lock`` so Tasks 2+ find a workbook per region.

    Runtime status values:
        ``"Running"`` during download and initially, ``"No CRs found"``
        (set by ``pcm.raw_report_downloader`` on empty ITSM results),
        ``"Creating Planning Sheet"`` and ``"Syncing CR Databases"`` during
        conversion/sync, and ``"Failed"`` on empty ITSM result or sync
        error. On normal completion ``run_task`` returns ``"Completed"``
        in its result dict and the dashboard ``_runner`` assigns it to
        ``runtime["status"]``; uncaught exceptions are caught by
        ``_runner``, which sets ``runtime["status"] = "Failed"``.

    File and DB side effects:
        Writes the raw CSV in the primary region folder (the dashboard
        runner copies it to other selected region folders via
        ``publish_region_output`` because task 1 is in
        ``REGION_FANOUT_TASK_IDS``), creates and distributes
        ``Standard_Planning_Sheet.xlsx`` per selected region, and performs
        CoW upserts on ``default`` (the replica sync command is not called).

    Args:
        request: Django request object (accepted for the task interface;
            not used inside ``run_task``).
        task: Task metadata dict containing at least ``name``.
        runtime: Per-run mutable runtime/status/handshake dictionary.
        GLOBAL_LOGS: Log list to append messages to (defaults to new list).
        timestamp_fn: Callable returning formatted timestamps.
        selected_date: Selected night date string (ISO or dateutil-parsable).
        user_email: ITSM account email used for login.
        user_name: Username recorded as ``Technical Validator``.
        regions: Selected region iterable (None handled by helpers as
            ``"all"`` primary region and empty ``selected_region_names``).

    Returns:
        dict: With keys ``status``, ``message``, ``download_ready``,
        ``download_name`` (path to the raw CSV, or ``""`` on no-CR failure),
        and ``counts`` (always ``{}``). ``status`` is ``"Completed"`` on
        normal completion (including when CSV exists but no rows match
        the status filter, which only logs and skips workbook/DB writes)
        or ``"Failed"`` when ITSM returned no CRs.

    Raises:
        Exception: Propagates login, download, CSV read, planning-sheet,
            or DB sync exceptions to the caller after logging details.
    """
    GLOBAL_LOGS = GLOBAL_LOGS or []
    timestamp_fn = timestamp_fn or _timestamp

    runtime["status"] = "Running"
    runtime["download_ready"] = False
    
    # Auth events are created once in make_runtime(); recreating them here
    # would make a submission set an event the waiting thread no longer holds.
    runtime["password_required"] = False
    runtime["password"] = None
    runtime["otp_required"] = False
    runtime["otp"] = None

    playwright = None
    browser=None
    context = None
    page = None

    with sync_playwright() as playwright:
        try:
            browser, context, page, GLOBAL_LOGS = pcm.itsm_logger(
                GLOBAL_LOGS,
                playwright,
                False,
                task,
                runtime,
                timestamp_fn,
                user_email,
                )

            GLOBAL_LOGS=pcm.raw_report_downloader(
                context, 
                page, 
                GLOBAL_LOGS, 
                task,
                runtime,
                timestamp_fn,
                date_=selected_date,
                region=primary_region(regions),
            )

            # raw_report_downloader flags this when ITSM returned no CR at all.
            # The RAW report CSV is never created in that case, so stop before
            # any CSV read/planning-sheet work and report a Failure status.
            no_crs_found = runtime.get("status") == "No CRs found"

            if page:
                GLOBAL_LOGS = pcm.itsm_logout(
                    page, 
                    task,
                    runtime,
                    GLOBAL_LOGS,
                    timestamp_fn
                    )

            if no_crs_found:
                region_label = (
                    ", ".join(selected_region_names(regions))
                    or primary_region(regions)
                    or "all regions"
                )
                message = (
                    f"No CR found in ITSM for {selected_date} (region(s): "
                    f"{region_label}). The RAW report CSV was not created, so "
                    f"{task['name']} stopped."
                )
                GLOBAL_LOGS.append(message)
                runtime["status"] = "Failed"
                return {
                    "status": "Failed",
                    "message": message,
                    "download_ready": False,
                    "download_name": "",
                    "counts": {},
                }

        except Exception as e:
            GLOBAL_LOGS.append(
                (   
                    f"Exception Occurred: {e.__class__.__name__}\n "
                    f"{traceback.format_exc()}\n "
                    f"{e}"
                )
            )
            raise

        finally:
            try:
                if playwright:
                    for obj_ in (browser, context, page):
                        if obj_:
                            obj_.close()
                            del obj_
                    
                        playwright.stop()
            
            except Exception:
                pass


    folder_date = task_date_label(1, selected_date)
    report_file_date = dp.parse(selected_date)
    region_name = primary_region(regions)

    report_file = str(
        format_env_path("RAW_REPORT_DOWNLOAD_FOLDER", folder_date, region_name)
        / f"PS_Core_Raw_Report_{report_file_date.strftime('%Y-%m-%d')}.csv"
    )
    encoding_thread = CustomThread(target=encoding_fetcher, args=(report_file,))
    encoding_thread.start()
    encoding = encoding_thread.join()

    report_df = pd.read_csv(report_file, encoding=encoding)

    report_df_filtered = report_df[report_df["Status*"].str.contains("Request For Authorization", case=False)]
    # Supersedes the RFA-only filter directly above with a three-status regex.
    valid_status= "|".join(["Request For Authorization", "Scheduled For Approval", "Request For Change"])
    report_df_filtered = report_df[report_df["Status*"].str.contains(valid_status, regex= True, case= False)]

    planning_workbook_folder = str(
        format_env_path("PLANNING_SHEET_DOWNLOAD_FOLDER", folder_date, region_name)
    )
    if not os.path.exists(planning_workbook_folder):
        os.makedirs(planning_workbook_folder, exist_ok=True)
        
    planning_workbook = os.path.join(planning_workbook_folder, str(os.getenv("PLANNING_SHEET_WORKBOOK_NAME")))

    if report_df_filtered.shape[0]>0:
        # The planning-sheet workbook is a shared file: serialise the write and
        # the immediately following read so another user's run cannot interleave.
        with file_lock(planning_workbook):
            GLOBAL_LOGS = raw_report_to_planning_sheet_converter(
                report_df_filtered, planning_workbook, GLOBAL_LOGS, runtime, selected_date = selected_date, user_name = user_name
                )

            planning_workbook_df = pd.read_excel(planning_workbook)
        GLOBAL_LOGS = sync_cr_databases(planning_workbook_df, GLOBAL_LOGS, runtime)

        # Task 2 and later tasks read one planning sheet per region. The raw
        # report is not region-filtered, so the same workbook is valid for
        # every selected region; copy the finished primary workbook into the
        # other region folders instead of making task 2 fail on a missing file.
        for target_region in selected_region_names(regions):
            target = str(
                format_env_path(
                    "PLANNING_SHEET_DOWNLOAD_FOLDER", folder_date, target_region
                )
                / os.getenv("PLANNING_SHEET_WORKBOOK_NAME")
            )
            if os.path.abspath(target) == os.path.abspath(planning_workbook):
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with file_lock(target):
                shutil.copy2(planning_workbook, target)
        GLOBAL_LOGS.append(
            "Planning sheet published to: "
            + ", ".join(selected_region_names(regions) or [region_name])
        )

    else:
        GLOBAL_LOGS.append(f"No CR found having status 'Request For Authorization' for {selected_date}")
        
    return {
        "status": "Completed",
        "message": f"{task['name']} completed successfully.",
        "download_ready": True,
        "download_name": report_file,
        "counts": {},
    }