"""Automation Task 2: "CR Hygiene Checks (Non-BPMS)".

Performs CR hygiene validation for planned non-BPMS CRs against ITSM (BMC
Remedy) and the planning sheet, updates the master database, and writes one
hygiene status workbook per selected region.

Inputs:
    - Database (``default``): active ``SelectedDateTable`` rows for execution
      date ``selected_date + 1`` day (repopulated from active
      ``MasterCRDatabase`` rows if none exist for that date), and
      ``CRWiseStatus`` rows whose ``CR_Hygiene_Checks`` is not ``"Success"``
      (case-insensitive). Further filtered to ``Planning Status`` equal to
      ``"planned"``, ``BPMS CR (Yes/No)`` equal to ``"no"``, and the selected
      regions when given. Rows whose ``Scheduled Start Date+`` falls outside
      the strict window ``(selected_date 21:00, next day 06:00)`` are excluded
      by ``file_reader_and_checker``.
    - ITSM via Playwright: CR work details table (plan types, attached file
      counts, notes), relationship nodes (filtered against the service-plus
      menu list), and CR search/change-management pages.
    - Planning workbooks ``Standard_Planning_Sheet.xlsx`` per region under
      ``PLANNING_SHEET_DOWNLOAD_FOLDER`` (sheet ``Planning_Sheet``).

Outputs:
    - Per-region ``CR_Hygiene_Checks_<region>.xlsx`` files (sheet
      ``Non_BPMS_CR_Hygiene_Checks``) under ``CR_HYGIENE_CHECKS_FILE`` with red
      (``FF5050``) highlights on failing cells and CR numbers, styled and saved
      via ``ExcelModifier``. Only written when qualifying rows remain after
      pre-checks.
    - Updated ``Planning_Sheet`` cells (``Node Details``, ``Impact``,
      ``Test Cases``) and styling in each selected region's planning workbook.
    - ``MasterCRDatabase`` and ``SelectedDateTable`` active rows updated with
      ``node_details``, ``impact`` and ``test_cases``; ``CRWiseStatus``
      ``CR_Hygiene_Checks`` set to ``"Success"`` per processed CR and then to
      ``"Unsuccess"`` for CRs that fail validation colorization.

Side effects:
    - When no active ``SelectedDateTable`` rows exist for ``selected_date + 1``
      day, deletes ALL rows in ``SelectedDateTable`` and bulk-creates fresh
      rows from ``MasterCRDatabase``.
    - Launches headed Chromium contexts, logs in to ITSM (password/OTP
      handshakes through ``runtime``), persists storage-state cookies, and logs
      out via ``pcm.session_breaker``.
    - Uses advisory ``file_lock`` locks on planning workbooks (``.lock`` files),
      copies a readable planning workbook into regions whose copy is missing
      or corrupt, moves non-zip summary files aside with a
      ``.corrupt-<timestamp>`` suffix, and uses module-global queues and dicts
      shared with worker threads. Mutates ``runtime`` and log lists.
"""

import os
import shutil
import traceback
import zipfile
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
import numpy as np
import dateutil.parser as dp
import dashboard.task_modules.dependencies.playwright_common_methods_ as pcm
import dashboard.task_modules.dependencies.extra_dependencies as ed
from dashboard.task_modules.dependencies.excel_modifier import ExcelModifier
from dashboard.views import _make_serializable, _timestamp
from queue import Queue
from threading import Thread
# from typing import List, Callable, AnyStr, Dict
from typing import List, Callable, AnyStr, Dict, Tuple, Optional
from dashboard.exceptions import CustomException
from typing import Any, AnyStr
from numpy.typing import ArrayLike
from collections import defaultdict
from django.conf import settings
from django.core.management import call_command
from django.db import transaction
from django.db.models import QuerySet
from django.http import JsonResponse
from django_pandas.io import read_frame
from dashboard.models import MasterCRDatabase, SelectedDateTable, CRWiseStatus
from dashboard.utils.file_locks import file_lock
from dashboard.utils.region_paths import (
    DEFAULT_REGION,
    format_env_path,
    primary_region,
    selected_region_names,
    task_date_label,
)
import dashboard.task_modules.dependencies.batch_methods as bm
from datetime import datetime, timedelta
from playwright.sync_api import sync_playwright

glogs = None
relationship_nodes_queue = None
work_detail_queue = None
cr_itsm_details_dictionary = None
cr_to_circle_checker_dictionary = None
work_details_cr_hygiene_dictionary = None
interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary = None






def cr_wise_status_modifier_update_func(
    cr: str,
    status: str = "Success"
):
    """Update the ``CR_Hygiene_Checks`` flag on a CR's active status row.

    Runs on the ``default`` database inside ``transaction.atomic`` and
    locks the row with ``select_for_update()`` before saving ``status``.

    Args:
        cr: CR number (``cr_no``) to update.
        status: New ``CR_Hygiene_Checks`` value (``"Success"`` by default;
            callers also pass ``"Unsuccess"`` or ``"Failed"``).

    Raises:
        CRWiseStatus.DoesNotExist: If no active ``CRWiseStatus`` row
            matches ``cr``.
    """
    with transaction.atomic(using='default'):
        cr_wise_status = CRWiseStatus.objects.using('default').select_for_update().get(cr_no=cr, is_active=True)
        cr_wise_status.CR_Hygiene_Checks = status
        cr_wise_status.save()
        # transaction.on_commit(lambda: sync_replica_task(), using='default')


def cr_details_update_func(
    cr: str,
    node_details: str,
    impact: str,
    test_cases: str
):
    """Update node, impact and test-case fields on master and selected tables.

    Updates active ``MasterCRDatabase`` and active ``SelectedDateTable``
    rows for ``cr_no == cr`` on ``default`` in one atomic transaction with
    ``select_for_update()`` row locks. Values pass through
    ``_make_serializable`` before assignment.

    Args:
        cr: CR number to update.
        node_details: New ``node_details`` value (CR relationship nodes).
        impact: New ``impact`` value (service impact assessment notes).
        test_cases: New ``test_cases`` value (test plan notes).

    Raises:
        MasterCRDatabase.DoesNotExist: If no active master row matches ``cr``.
        SelectedDateTable.DoesNotExist: If no active selected-date row
            matches ``cr`` (can occur if rows were replaced after selection).
    """
    with transaction.atomic(using='default'):
        master_cr = MasterCRDatabase.objects.using('default').select_for_update().get(cr_no=cr, is_active=True)
        master_cr.node_details = _make_serializable(node_details)
        master_cr.impact = _make_serializable(impact)
        master_cr.test_cases = _make_serializable(test_cases)
        master_cr.save()

        selected_date_table = SelectedDateTable.objects.using('default').select_for_update().get(cr_no=cr, is_active=True)
        selected_date_table.node_details = _make_serializable(node_details)
        selected_date_table.impact = _make_serializable(impact)
        selected_date_table.test_cases = _make_serializable(test_cases)
        selected_date_table.save()
        # transaction.on_commit(lambda: sync_replica_task(), using='default')


def _persist_cr_hygiene_updates(cr, node_details, impact, test_cases):
    """Persist one CR's hygiene result, keeping the per-CR write order.

    Runs on the update pool. ``cr_details_update_func`` and
    ``cr_wise_status_modifier_update_func`` each use their own short atomic
    transaction on distinct rows, so different CRs can run concurrently.

    Args:
        cr: CR number to update.
        node_details: Relationship node details string.
        impact: Service impact assessment notes.
        test_cases: Test plan notes string.

    Raises:
        Exception: Database errors propagate to the caller's Future.
    """
    cr_details_update_func(cr, node_details, impact, test_cases)
    cr_wise_status_modifier_update_func(cr, "Success")


# def sync_replica_task():
#     # self.update_state(state='RUNNING')
#     # sync_id = self.request.id
#     try:
#         call_command('sync_replica')
#         # cache.set(f'replica_sync_{sync_id}_status', 'complete', None)
#     except Exception as e:
#         # cache.set(f'replica_sync_{sync_id}_status', 'failed', None)
#         raise


def validation_file_colorizer(
    df: pd.DataFrame, 
    excel_modifier_obj: ExcelModifier,
    interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary_local: Dict[Dict[AnyStr, AnyStr]],
    logs: list
) -> list:
    """Highlight failing cells in an open summary workbook and flag bad CRs.

    For each unique stripped ``CR No`` in ``df``, checks the summary
    worksheet row located via ``excel_modifier_obj.get_cell_based_on_value``.
    A cell fails when its stripped lowercase text is in
    ``wrong_value_list`` (``invalid``, ``not mentioned``, ``no``, ``tempna``,
    ``none``, ``na``, ``n/a``, empty, ``file not found``). Standard columns
    checked (only when present in ``df.columns``) are ``Circle``,
    ``Install Plan Attached``, ``Backout Plan Attached``,
    ``Node Count Remarks``, ``Node Details``, ``Test Plan Attached``,
    ``Risk Remarks``, ``All Applicable Task Status`` and
    ``Install Plan Attachment Name``.

    Additionally:
    - When ``Manual DLD Name Status``, ``Manual DLD File Name Status`` and
      ``Install Plan Type`` are all columns and ``Install Plan Type`` is
      ``"manual"``, checks the two manual DLD status columns.
    - When ``cr`` is in the inter-domain check dictionary, colors
      ``Inter-Domain KPI Required`` and/or ``Inter-Domain Measuring KPIs``
      red when their boolean flags are False.

    Failing cells are filled with ``"FF5050"`` (red). If any check failed
    for the CR, the ``CR No`` cell is also colored red and
    ``cr_wise_status_modifier_update_func(cr, "Unsuccess")`` persists
    ``"Unsuccess"`` to ``CRWiseStatus`` on ``default``.

    Important: this function only mutates the in-memory workbook object;
    it never calls ``save()``. Callers persist the fills via
    ``ExcelModifier`` (e.g. ``normal_styler()``).

    Args:
        df: Summary ``DataFrame`` whose ``CR No`` values identify rows.
        excel_modifier_obj: ``ExcelModifier`` wrapping the summary workbook.
        interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary_local:
            Mapping of CR number to dict with boolean flags
            ``"Inter-Domain KPI Required"`` and ``"Inter-Domain Measuring KPIs"``.
        logs: Mutable log list.

    Returns:
        list: ``logs`` with ``"Validation File Colorized Successfully"``
        appended.

    Raises:
        KeyError: If expected summary headers (e.g. ``CR No``, ``Circle``,
            ``Test Plan Attached``, ``Backout Plan Attached``,
            ``Node Count Remarks``, ``Risk Remarks`` or inter-domain KPI
            columns) are missing from the workbook.
        Exception: Database errors from ``CRWiseStatus`` updates propagate.
    """
    unique_crs = df["CR No"].astype(str).str.strip().unique()
    red_color = "FF5050"
    
    col_loc_dict = {
        "Circle": excel_modifier_obj.column_index("Circle"),
        "Node Details": excel_modifier_obj.column_index("Node Details"),
        "Node Count Remarks": excel_modifier_obj.column_index("Node Count Remarks"),
        "Manual DLD Name Status": excel_modifier_obj.column_index("Manual DLD Name Status") if "Manual DLD Name Status" in df.columns else 0,
        "Manual DLD File Name Status": excel_modifier_obj.column_index("Manual DLD File Name Status") if "Manual DLD File Name Status" in df.columns else 0,
        "All Applicable Task Status": excel_modifier_obj.column_index("All Applicable Task Status") if "All Applicable Task Status" in df.columns else 0,
        "Install Plan Attachment Name": excel_modifier_obj.column_index("Install Plan Attachment Name") if "Install Plan Attachment Name" in df.columns else 0,
        "Install Plan Type": excel_modifier_obj.column_index("Install Plan Type") if "Install Plan Type" in df.columns else 0,
        "Install Plan Attached": excel_modifier_obj.column_index("Install Plan Attached") if "Install Plan Attached" in df.columns else 0,
        "Test Plan Attached": excel_modifier_obj.column_index("Test Plan Attached"),
        "Backout Plan Attached": excel_modifier_obj.column_index("Backout Plan Attached"),
        "Risk Remarks": excel_modifier_obj.column_index("Risk Remarks")
        }
    
    interdomain_kpi_required_column_index = excel_modifier_obj.column_index("Inter-Domain KPI Required")
    interdomain_measuring_kpis_column_index = excel_modifier_obj.column_index("Inter-Domain Measuring KPIs")
    
    wrong_value_list = ["invalid", "not mentioned", "no", "tempna", "none", "na", "n/a", "", "file not found"]
    
    columns_to_check_for_in_loop = [
        "Circle",
        "Install Plan Attached",
        "Backout Plan Attached",
        "Node Count Remarks",
        "Node Details",
        "Test Plan Attached",
        "Risk Remarks",
        "All Applicable Task Status",
        "Install Plan Attachment Name"
    ]
    
    i = 0
    while i < unique_crs.size:
        cr = unique_crs[i]
        error_found = False
        cr_row, cr_column = excel_modifier_obj.get_cell_based_on_value("CR No", cr)
        
        j = 0
        while j < len(columns_to_check_for_in_loop):
            column = columns_to_check_for_in_loop[j]
            column_loc = col_loc_dict[column]
            if column in df.columns:
                # Debug: Check if cr_row or column_loc is None
                # if cr_row is None:
                #     print(f"DEBUG: cr_row is None for CR: {cr}")
                # if column_loc is None:
                #     print(f"DEBUG: column_loc is None for column: {column}")
                raw_data = excel_modifier_obj.get_data(cr_row, column)
                # print(f"DEBUG: Raw cell value at ({cr_row}, {column_loc}) for column '{column}': {raw_data}")
                data = str(raw_data)
                if data.strip().lower() in wrong_value_list:
                    error_found = True
                    excel_modifier_obj.colorizer_based_on_cell_value(cr_row, column_loc, red_color)
            j += 1
            
        if ("Manual DLD Name Status" in df.columns and "Manual DLD File Name Status" in df.columns) and ("Install Plan Type" in df.columns):
            if excel_modifier_obj.get_data(cr_row, "Install Plan Type").strip().lower() == "manual":
                if str(excel_modifier_obj.get_data(cr_row, "Manual DLD Name Status")).lower() in wrong_value_list:
                    error_found = True
                    excel_modifier_obj.colorizer_based_on_cell_value(cr_row, col_loc_dict["Manual DLD Name Status"], red_color)
                if str(excel_modifier_obj.get_data(cr_row, "Manual DLD File Name Status")).strip().lower() in wrong_value_list:
                    error_found = True
                    excel_modifier_obj.colorizer_based_on_cell_value(cr_row, col_loc_dict["Manual DLD File Name Status"], red_color)
                    
        if cr in interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary_local:
            if not interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary_local[cr]["Inter-Domain KPI Required"]:
                excel_modifier_obj.colorizer_based_on_cell_value(cr_row, interdomain_kpi_required_column_index, red_color)
                error_found = True
            
            if not interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary_local[cr]["Inter-Domain Measuring KPIs"]:
                excel_modifier_obj.colorizer_based_on_cell_value(cr_row, interdomain_measuring_kpis_column_index, red_color)
                error_found = True
        
        if error_found:
            excel_modifier_obj.colorizer_based_on_cell_value(cr_row, cr_column, red_color)
            # Updates DB status here; red workbook fills are saved by the caller.
            cr_wise_status_modifier_update_func(cr, "Unsuccess")
        i += 1
    
    logs.append(
            "Validation File Colorized Successfully"
        )
    
    return logs


def interdomain_measuring_kpis_remarks_lambda_func(x:str) -> str:   
    # __contains__ checks a literal substring; the pipes are not regex OR.
    """Format the inter-domain measuring KPIs cell for the summary table.

    Args:
        x: Raw measuring KPIs value (usually a string).

    Returns:
        str: ``"Not Mentioned"`` if ``x`` is ``pd.isna`` or its stripped
        lowercase form contains the literal substring ``"none|na|n/a"``
        (plain substring check via ``__contains__``; the pipes are NOT
        regex alternation), otherwise ``str(x).strip()``.
    """
    return "Not Mentioned" if pd.isna(x) or str(x).strip().lower().__contains__('none|na|n/a') else str(x).strip()


# Column order of the per-region status workbook; also used to emit a
# header-only file for a selected region that has no CRs.
CR_HYGIENE_SUMMARY_COLUMNS = [
    "CR No", "Circle", "Risk", "Activity Description", "Impact",
    "Test Plan Notes", "Node Details", "Node Count", "Node Count Remarks",
    "Install Plan Attached", "Test Plan Attached", "Backout Plan Attached",
    "Inter-Domain Activity", "Inter-Domain KPI Required",
    "Inter-Domain Measuring KPIs", "Risk Remarks",
]


def _planning_workbook_path(date_, region):
    """Compute the planning workbook path for a task 2 date and region.

    Uses ``PLANNING_SHEET_DOWNLOAD_FOLDER`` with ``task_date_label(2, date_)``
    (``dd-Mon-yy`` label from ``date_``) and ``region``, joined with
    ``PLANNING_SHEET_WORKBOOK_NAME``. Pure path formatting: creates no
    directories or files.

    Args:
        date_: Date or date string used to build the folder label.
        region: Region name passed to ``format_env_path``.

    Returns:
        str: Full path to ``Standard_Planning_Sheet.xlsx`` (or the name from
        ``PLANNING_SHEET_WORKBOOK_NAME``).
    """
    return str(
        format_env_path(
            "PLANNING_SHEET_DOWNLOAD_FOLDER",
            task_date_label(2, date_),
            region,
        )
        / os.getenv("PLANNING_SHEET_WORKBOOK_NAME")
    )


def _open_summary_writer(path: str):
    """Open the per-region status workbook, replacing a corrupt leftover file.

    A run that fails between opening the writer and closing it can leave a
    zero-byte/invalid xlsx behind. Pandas would then raise ``BadZipFile`` on
    the next append, so an unreadable file is moved aside and a fresh workbook
    is created instead of failing the whole task.

    Args:
        path: Path to the summary ``.xlsx`` workbook.

    Returns:
        pd.ExcelWriter: Append-mode writer (``if_sheet_exists="replace"``)
        for a valid existing workbook, or a fresh write-mode writer after
        moving/removing an unreadable file.
    """
    if os.path.exists(path):
        if zipfile.is_zipfile(path):
            return pd.ExcelWriter(
                path,
                engine="openpyxl",
                mode="a",
                if_sheet_exists="replace",
            )
        try:
            corrupt_path = (
                f"{path}.corrupt-{datetime.now().strftime('%Y%m%d%H%M%S')}"
            )
            os.replace(path, corrupt_path)
        except OSError:
            os.remove(path)
    return pd.ExcelWriter(path, engine="openpyxl", mode="w")


def validation_summary_writer_and_planning_sheet_updater(filtered_df: pd.DataFrame, logs: list, date_: datetime, regions=None) -> list:
    """Write one status file per selected region, holding only that region's CRs.

    Iterates ``selected_region_names(regions)`` (or ``[DEFAULT_REGION]``
    when empty) and, when ``filtered_df`` has a ``Region`` column, filters
    rows per region by case-insensitive stripped equality (otherwise
    passes ``filtered_df`` unchanged). Locates a fallback planning workbook:
    the first region planning path that exists and is a valid xlsx zip.

    For each region:
    - If the region planning workbook is missing/corrupt and a valid
      fallback exists elsewhere, copies it under ``file_lock(workbook)``
      (creating parent folders) and logs the reuse; otherwise logs that
      planning updates will be skipped.
    - Calls ``_validation_summary_writer_and_planning_sheet_updater_locked``
      inside ``file_lock(workbook)`` to serialise concurrent access to the
      shared planning workbook across processes and threads.

    Args:
        filtered_df: Qualifying CR ``DataFrame`` for the run.
        logs: Mutable log list.
        date_: Parsed night ``selected_date``.
        regions: Selected regions iterable (None defaults to ``all``).

    Returns:
        list: The accumulated ``logs`` list.

    Raises:
        Exception: Propagates file lock timeouts, copy errors, or Excel/DB
            exceptions from the locked worker.
    """
    region_list = selected_region_names(regions) or [DEFAULT_REGION]
    region_column = "Region" if "Region" in filtered_df.columns else None

    workbooks = {
        region: _planning_workbook_path(date_, region)
        for region in region_list
    }
    # Task 1 writes the planning sheet in the primary region folder. If a
    # selected region has no copy yet (an older run, or a task 1 run that only
    # covered the primary region), reuse the first readable copy rather than
    # failing on a missing/corrupt workbook.
    source_workbook = next(
        (
            path
            for path in workbooks.values()
            if os.path.isfile(path) and zipfile.is_zipfile(path)
        ),
        None,
    )

    for region in region_list:
        if region_column:
            sub_df = filtered_df.loc[
                filtered_df[region_column]
                .astype(str)
                .str.strip()
                .str.lower()
                .eq(region)
            ]
        else:
            sub_df = filtered_df

        workbook = workbooks[region]
        if not (os.path.isfile(workbook) and zipfile.is_zipfile(workbook)):
            if source_workbook and os.path.abspath(source_workbook) != os.path.abspath(workbook):
                os.makedirs(os.path.dirname(workbook), exist_ok=True)
                with file_lock(workbook):
                    shutil.copy2(source_workbook, workbook)
                logs.append(
                    f"Planning sheet for {region} was missing; reused the copy "
                    f"from {os.path.dirname(source_workbook)}."
                )
            else:
                logs.append(
                    f"Planning sheet for {region} was not found; the status file "
                    "will be written without planning-sheet updates."
                )

        with file_lock(workbook):
            logs = _validation_summary_writer_and_planning_sheet_updater_locked(
                sub_df, logs, date_, region, workbook=workbook
            )
    return logs


def _validation_summary_writer_and_planning_sheet_updater_locked(filtered_df: pd.DataFrame, logs: list, date_: datetime, region=None, workbook=None) -> list:
    """Write one region's summary workbook and update its planning sheet.

    Caller (``validation_summary_writer_and_planning_sheet_updater``) is
    expected to hold ``file_lock(workbook)``. Steps:

    1. Computes ``summary_excel_file_path`` from ``CR_HYGIENE_CHECKS_FILE``
       with ``task_date_label(2, date_)`` and ``region``, creating the
       parent folder if needed. Sheet name is ``"Non_BPMS_CR_Hygiene_Checks"``.
    2. If ``filtered_df`` is non-empty, opens ``ExcelModifier`` on the
       planning workbook ``Planning_Sheet`` when it is a readable xlsx
       (otherwise ``None`` and planning cell updates are skipped).
    3. Builds summary rows in ``CR_HYGIENE_SUMMARY_COLUMNS`` order. Note
       the loop iterates ``i`` over ``range(len(unique_crs))`` but reads
       ``cr = filtered_df.iloc[i, cr_column]`` (the i-th row's CR rather
       than ``unique_crs[i]``); ``temp_df`` then selects matching rows by
       stripped CR. Pulls impact/test plan notes and plan availability from
       ``work_details_cr_hygiene_dictionary``, relationship nodes from
       ``cr_itsm_details_dictionary``, node count remarks from
       ``node_counts_remarks_maker`` and risk remarks from ``risk_remarks_func``.
    4. Updates ``Node Details``, ``Impact`` and ``Test Cases`` cells on the
       planning sheet when ``excel_modifier_obj`` exists, then saves it and
       runs ``ed.workbook_styling(workbook)`` (header fill, borders, alignment,
       hidden Mail Id sheet handling and column formatting).
    5. Submits ``_persist_cr_hygiene_updates`` to a ``ThreadPoolExecutor``
       with ``CR_HYGIENE_DB_WORKERS`` workers (default 4, capped by unique
       CR count). Shuts down the pool (twice in existing code) and logs
       exceptions from ``future.result()`` to ``logs`` rather than raising
       (the second loop can log the same failure again).
    6. Builds ``df`` with ``CR_HYGIENE_SUMMARY_COLUMNS``, replaces nulls and
       ``"nan"`` (case-insensitive) with ``"NA"`` and ``"TempNA"`` with
       ``""``, then writes the sheet via ``_open_summary_writer`` (also
       writes a header-only workbook when ``filtered_df`` is empty).
    7. Runs ``validation_file_colorizer`` (which can set DB status to
       ``"Unsuccess"``) and ``normal_styler()`` on the summary workbook;
       ``normal_styler()`` saves the file and repaints only header fills,
       leaving red data cells intact.

    Args:
        filtered_df: Region-filtered qualifying CR rows.
        logs: Mutable log list.
        date_: Parsed night ``selected_date`` (drives ``dd-Mon-yy`` label).
        region: Region key for output paths (defaults to None).
        workbook: Planning workbook path; computed from ``date_``/``region``
            via ``_planning_workbook_path`` when None.

    Returns:
        list: The ``logs`` list with summary/colorization messages.

    Raises:
        KeyError: If ``filtered_df`` or the planning workbook is missing
            expected columns.
        Exception: Excel file read/write/styling errors propagate; per-CR
            DB errors are caught and logged instead.
    """
    global interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary
    global cr_itsm_details_dictionary
    global work_details_cr_hygiene_dictionary
    global cr_to_circle_checker_dictionary
    global nodes_count_remarks_dictionary
    
    if workbook is None:
        workbook = _planning_workbook_path(date_, region)
    summary_excel_file_path = str(
        format_env_path("CR_HYGIENE_CHECKS_FILE", task_date_label(2, date_), region)
    )

    summary_excel_folder = os.path.dirname(summary_excel_file_path)

    if not os.path.exists(summary_excel_folder):
        os.makedirs(summary_excel_folder, exist_ok=True)

    sheet_name = "Non_BPMS_CR_Hygiene_Checks"

    dictionary_for_df = defaultdict(list)
    planning_available = (
        os.path.isfile(workbook) and zipfile.is_zipfile(workbook)
    )

    if not filtered_df.empty:
        # A missing planning sheet must not lose the status rows: the summary
        # is still written, only the planning-sheet cell updates are skipped.
        excel_modifier_obj = (
            ExcelModifier(workbook, "Planning_Sheet", wrap_text=True)
            if planning_available
            else None
        )
        
        activity_description_column = filtered_df.columns.get_loc("Activity Description")
        circle_column = filtered_df.columns.get_loc('Circle')
        # impact_column = filtered_df.columns.get_loc('Impact')
        risk_column = filtered_df.columns.get_loc('Risk')
        interdomain_activity_column = filtered_df.columns.get_loc('Inter-Domain Activity')
        interdomain_kpi_required_column = filtered_df.columns.get_loc('Inter-Domain KPI Required')
        interdomain_measuring_kpis_column = filtered_df.columns.get_loc('Inter-Domain Measuring KPIs')
        node_count_column = filtered_df.columns.get_loc("Node Count")
        cr_column = filtered_df.columns.get_loc("CR No")
        
        unique_crs = filtered_df['CR No'].astype(str).unique()
        
        # Per-CR persistence touches independent rows in short atomic
        # transactions, so fan it out on a bounded pool instead of starting a
        # thread and joining it immediately for every CR.
        db_workers = max(1, int(os.getenv("CR_HYGIENE_DB_WORKERS", "4") or 4))
        db_pool = ThreadPoolExecutor(
            max_workers=min(db_workers, max(1, int(unique_crs.size))),
            thread_name_prefix="hygiene-db",
        )
        db_futures = []
        try:
            i = 0
            while i < unique_crs.size:
                # Reads row i rather than unique_crs[i]; assumes unique CRs sit first.
                cr = filtered_df.iloc[i, cr_column]
                temp_df = filtered_df.loc[filtered_df['CR No'].astype(str).str.strip() == cr]

                dictionary_for_df["CR No"].append(cr)

                dictionary_for_df["Circle"].append(
                    str(temp_df.iloc[0, circle_column]).strip()
                )

                dictionary_for_df["Risk"].append(
                    str(temp_df.iloc[0, risk_column]).strip()
                )

                dictionary_for_df["Activity Description"].append(
                    str(temp_df.iloc[0, activity_description_column]).strip())

                dictionary_for_df["Impact"].append(
                    work_details_cr_hygiene_dictionary[cr]["Service_impact_assessment_notes"]
                )

                dictionary_for_df["Test Plan Notes"].append(
                    work_details_cr_hygiene_dictionary[cr]["Test_plan_notes"]
                )

                dictionary_for_df["Node Details"].append(
                    ',\n'.join(cr_itsm_details_dictionary[cr]["relationship_nodes"])
                    if cr in cr_itsm_details_dictionary
                    else ""
                )

                dictionary_for_df["Node Count"].append(
                    temp_df.iloc[0, node_count_column]
                )

                dictionary_for_df["Node Count Remarks"].append(
                    node_counts_remarks_maker(cr)
                )

                dictionary_for_df["Install Plan Attached"].append(
                    "Yes"
                    if cr in work_details_cr_hygiene_dictionary and work_details_cr_hygiene_dictionary[cr]["Install_plan_availability"]
                    else "No"
                )

                dictionary_for_df["Test Plan Attached"].append(
                    "Yes"
                    if cr in work_details_cr_hygiene_dictionary and work_details_cr_hygiene_dictionary[cr]["Test_plan_availability"]
                    else "No"
                )

                dictionary_for_df["Backout Plan Attached"].append(
                    "Yes"
                    if cr in work_details_cr_hygiene_dictionary and work_details_cr_hygiene_dictionary[cr]["Backout_plan_availability"]
                    else "No"
                )

                dictionary_for_df["Inter-Domain Activity"].append(
                    str(temp_df.iloc[0, interdomain_activity_column]).strip()
                )

                dictionary_for_df["Inter-Domain KPI Required"].append(
                    str(temp_df.iloc[0, interdomain_kpi_required_column]).strip()
                )

                dictionary_for_df["Inter-Domain Measuring KPIs"].append(
                    interdomain_measuring_kpis_remarks_lambda_func(
                        str(temp_df.iloc[0, interdomain_measuring_kpis_column]).strip()
                    )
                )

                dictionary_for_df["Risk Remarks"].append(
                    risk_remarks_func(temp_df.iloc[0])
                )

                if excel_modifier_obj is not None:
                    row, _ = excel_modifier_obj.get_cell_based_on_value("CR No", cr)
                    excel_modifier_obj.value_adder("Node Details", value=dictionary_for_df["Node Details"][-1], row=row)
                    excel_modifier_obj.value_adder("Impact", value=dictionary_for_df["Impact"][-1], row=row)
                    excel_modifier_obj.value_adder("Test Cases", value=dictionary_for_df["Test Plan Notes"][-1], row=row)
                db_futures.append(db_pool.submit(
                    _persist_cr_hygiene_updates,
                    cr,
                    dictionary_for_df["Node Details"][-1],
                    dictionary_for_df["Impact"][-1],
                    dictionary_for_df["Test Plan Notes"][-1],
                ))
                i += 1

            if excel_modifier_obj is not None:
                excel_modifier_obj.save()
                ed.workbook_styling(workbook)

        finally:
            db_pool.shutdown(wait=True)

        # Surface any CR write failure in the task log.
        for future in db_futures:
            try:
                future.result()
            except Exception as exc:
                logs.append(
                    f"{_timestamp()} -- CR update failed: "
                    f"{type(exc).__name__}: {exc}"
                )

        db_pool.shutdown(wait=True)
        for future in db_futures:
            try:
                future.result()
            except Exception as exc:
                logs.append(
                    f"{_timestamp()} -- CR update failed: "
                    f"{type(exc).__name__}: {exc}"
                )

    df = pd.DataFrame(dictionary_for_df, columns=CR_HYGIENE_SUMMARY_COLUMNS)
    df = df.where(pd.notna(df), "NA")
    df = df.replace(to_replace=r"(?i)^nan$", value='NA', regex=True)
    df = df.where(df != "TempNA", "")

    # Open the writer only after the planning-sheet work has succeeded, so a
    # crash cannot leave a zero-byte workbook that breaks the next run.
    excel_file = _open_summary_writer(summary_excel_file_path)
    try:
        df.to_excel(excel_file, sheet_name=sheet_name, index=False)
    finally:
        excel_file.close()

    neo_excel_modifier_obj = ExcelModifier(
        summary_excel_file_path, sheet_name, wrap_text=True
    )
    
    logs = validation_file_colorizer(
        df, 
        neo_excel_modifier_obj, 
        interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary, 
        logs
    )
    # normal_styler() saves the summary file and only repaints header fills.
    neo_excel_modifier_obj.normal_styler()
    
    
    return logs


def risk_remarks_func(row: pd.Series) -> str:
    """Compute the ``Risk Remarks`` value (``"Valid"`` or ``"Invalid"``) for a row.

    Reads ``Impact`` and ``Risk`` (``"NA"`` when NaN, else stripped string).
    The code first sets ``"Invalid"`` when either value is ``""``/``"NA"``,
    then immediately runs a second ``if/else`` whose ``else`` overwrites
    ``result`` with ``"Valid"``. Consequently, the actual return value is
    ``"Invalid"`` only when ``Risk`` lowercased is ``"1-extensive/widespread"``
    and ``Impact`` lowercased starts with ``"nsa"``, ``"non-service"``,
    ``"not service"`` or ``"non service"``; all other cases return ``"Valid"``
    (including missing Impact/Risk values).

    Args:
        row: A ``pd.Series`` with ``Impact`` and ``Risk`` entries.

    Returns:
        str: ``"Invalid"`` for the extensive-risk/non-service combination,
        otherwise ``"Valid"``.
    """
    impact_value = ""
    risk_value = ""
    result = ""
    
    if row.isna()['Impact']:
        impact_value = "NA"
        
    else:
        impact_value = str(row['Impact']).strip()
    
    if row.isna()['Risk']:
        risk_value = "NA"
    
    else:
        risk_value = str(row['Risk']).strip()
    
    # Now making the if else ladder for giving out risk remarks
    if impact_value in ["", "NA"] or risk_value in ["", "NA"]:
        result = "Invalid"
    
    # The else below belongs to this if and overwrites the missing-value Invalid.
    if risk_value.lower() == "1-extensive/widespread" and impact_value.lower().startswith(("nsa", "non-service", "not service", "non service")):
        result = "Invalid"
    
    else:
        result = "Valid"
    
    return result


def plan_files_cr_hygiene():
    """Populate plan availability and note fields from ITSM work details.

    Reads the global ``cr_itsm_details_dictionary`` and, for each CR,
    inspects its ``"work_details"`` DataFrame after coercing ``Files`` to
    integer (NaN -> 0) and ``Notes`` to string. Finds the latest (first)
    row whose ``Type`` starts with ``test``, ``backout``, ``install`` or
    ``service impact`` (case-insensitive after strip) and writes into the
    global ``work_details_cr_hygiene_dictionary[cr]``:

    - ``Test_plan_availability`` / ``Backout_plan_availability`` /
      ``Install_plan_availability``: True iff ``Files > 0`` on that row.
    - ``Test_plan_notes`` and ``Service_impact_assessment_notes``: notes
      text from the matching first row (default ``""``).

    Returns None; mutates ``work_details_cr_hygiene_dictionary`` in place.
    No-op when ``cr_itsm_details_dictionary`` is empty/None.
    """
    global work_details_cr_hygiene_dictionary
    global cr_itsm_details_dictionary
        
    if cr_itsm_details_dictionary:
        cr_list = list(cr_itsm_details_dictionary.keys())
        i = 0
        while i < len(cr_list):
            cr = cr_list[i]
            cr_df = cr_itsm_details_dictionary[cr]["work_details"]
            
            cr_df["Files"] = pd.to_numeric(cr_df["Files"], errors="coerce").fillna(0).astype(int)
            cr_df["Notes"] = cr_df["Notes"].fillna("").astype(str) # NA, N/A, NaN, naN, etc.
            type_values = cr_df["Type"].astype(str).str.strip().values.tolist()
            
            work_details_cr_hygiene_dictionary[cr]["Test_plan_availability"] = False
            work_details_cr_hygiene_dictionary[cr]["Test_plan_notes"] = ""
            work_details_cr_hygiene_dictionary[cr]["Service_impact_assessment_notes"] = ""
            work_details_cr_hygiene_dictionary[cr]["Backout_plan_availability"] = False
            work_details_cr_hygiene_dictionary[cr]["Install_plan_availability"] = False
            
            # if "Test Plan" in type_values:
            if any(x.strip().lower().startswith("test") for x in type_values):
                test_plan_df = cr_df.loc[cr_df["Type"].astype(str).str.strip().str.lower().str.startswith("test")]
                test_plan_files_attached_in_latest_entry = test_plan_df.iloc[0, test_plan_df.columns.get_loc("Files")]
                test_plan_notes_in_latest_entry = str(test_plan_df.iloc[0, test_plan_df.columns.get_loc("Notes")])
                
                if test_plan_files_attached_in_latest_entry > 0:
                    work_details_cr_hygiene_dictionary[cr]["Test_plan_availability"] = True
                
                if len(test_plan_notes_in_latest_entry) > 0:
                    work_details_cr_hygiene_dictionary[cr]["Test_plan_notes"] = test_plan_notes_in_latest_entry
            
            # if "Backout Plan" in type_values:
            if any(x.strip().lower().startswith("backout") for x in type_values):
                backout_plan_df = cr_df.loc[cr_df["Type"].astype(str).str.strip().str.lower().str.startswith("backout")]
                backout_plan_files_attached_in_latest_entry = backout_plan_df.iloc[0, backout_plan_df.columns.get_loc("Files")]
                
                if backout_plan_files_attached_in_latest_entry > 0:
                    work_details_cr_hygiene_dictionary[cr]["Backout_plan_availability"] = True
                
            # if "Install Plan" in type_values:
            if any(x.strip().lower().startswith("install") for x in type_values):
                install_plan_df = cr_df.loc[cr_df["Type"].astype(str).str.strip().str.lower().str.startswith("install")]
                install_plan_attached_in_latest_entry = install_plan_df.iloc[0, install_plan_df.columns.get_loc("Files")]
                
                if install_plan_attached_in_latest_entry > 0:
                    work_details_cr_hygiene_dictionary[cr]["Install_plan_availability"] = True
            
            # if 'Service Impact Assessment' in type_values:
            if any(x.strip().lower().startswith("service impact") for x in type_values):
                service_impact_assessment_df = cr_df.loc[cr_df["Type"].astype(str).str.strip().str.lower().str.startswith("service impact")]
                service_impact_assessment_notes_in_latest_entry = str(service_impact_assessment_df.iloc[0, service_impact_assessment_df.columns.get_loc("Notes")])
                
                if len(service_impact_assessment_notes_in_latest_entry) > 0:
                    work_details_cr_hygiene_dictionary[cr]["Service_impact_assessment_notes"] = service_impact_assessment_notes_in_latest_entry
            
            i += 1


def interdomain_kpi_activity_name_interdomain_kpi_required_check(df: pd.DataFrame):
    """Evaluate inter-domain KPI consistency flags per CR into a global dict.

    For each unique stripped ``CR No`` in ``df`` (first matching row's
    values), populates
    ``interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]``:

    - ``"Inter-Domain Measuring KPIs"``: True when ``Inter-Domain KPI Required``
      is not ``"yes"`` or when the measuring KPIs value (lowercased, stripped)
      is not in ``["no", "none", "na", "n/a", "", "tempna", "nan"]``. Also
      forced False below when ``Inter-Domain Activity`` is ``"yes"`` and
      measuring KPIs is in that placeholder list.
    - ``"Inter-Domain KPI Required"``: True when ``Inter-Domain Activity``
      is not ``"yes"``; when ``Inter-Domain Activity`` is ``"yes"``, True iff
      ``Inter-Domain KPI Required`` itself is ``"yes"``.

    Returns None; updates the module global dictionary in place. No-op
    when the global dict or ``df`` is None.

    Args:
        df: CR rows with ``CR No``, ``Inter-Domain KPI Required``,
            ``Inter-Domain Activity`` and ``Inter-Domain Measuring KPIs``.
    """
    global interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary
    
    if interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary is not None and df is not None:
        crs = df["CR No"].astype(str).str.strip().unique()
        i = 0
        while i < len(crs):
            cr = crs[i]
            # print(f"\n{cr= }")
            temp_df = df.loc[df["CR No"].astype(str).str.strip() == cr]
            # print(temp_df[["CR No", "Inter-Domain KPI Required", "Inter-Domain Activity", "Inter-Domain Measuring KPIs"]])
            # print(f"{temp_df.columns = }")
            if temp_df.shape[0] > 0:
                required_value = str(temp_df["Inter-Domain KPI Required"].iloc[0]).strip().lower()
                required_interdomain_activity_value = str(temp_df["Inter-Domain Activity"].iloc[0]).strip().lower()
                required_interdomain_measuring_kpi_value = str(temp_df["Inter-Domain Measuring KPIs"].iloc[0]).strip().lower()
                
                # if required_value == "yes":
                # TODO: Add logic to handle the case when CR is in the dictionary
                # if str(temp_df.iloc[0, temp_df.columns.get_loc("Inter-Domain KPI Required")]).strip().lower() == "yes":
                # print(f"Inter-Domain KPI Required: {required_value=}")
                # print(f"Inter-Domain Activity: {required_interdomain_activity_value=}")
                # print(f"Inter-Domain Measuring KPIs: {required_interdomain_measuring_kpi_value=}\n\n")
                
                if required_value == "yes":
                    if required_interdomain_measuring_kpi_value not in ["no", "none", "na", "n/a",  "", "tempna", "nan"]:
                        interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]["Inter-Domain Measuring KPIs"] = True
                    else:
                        interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]["Inter-Domain Measuring KPIs"] = False
                else:
                    interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]["Inter-Domain Measuring KPIs"] = True
                    
                if required_interdomain_activity_value == "yes":
                    if required_value == "yes":
                        interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]["Inter-Domain KPI Required"] = True
                    
                    else:
                        interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]["Inter-Domain KPI Required"] = False
                        
                    if required_interdomain_measuring_kpi_value in ["no", "none", "na", "n/a", "", "tempna", "nan"]:
                        interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]["Inter-Domain Measuring KPIs"] = False
                else:
                    interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]["Inter-Domain KPI Required"] = True
            i += 1


def itsm_thread_task(cr_batch: List[AnyStr], session_file: Optional[str] = None):
    """Process one CR batch in its own browser/context.

    Batches are run one at a time by ``itsm_job_starter``: contexts created
    from the same ITSM storage state share one BMC Remedy session, so parallel
    contexts would reset each other's search form. A failure inside the batch is
    logged and the remaining CRs are still attempted; the batch is reported as
    failed afterwards so the caller can continue with the next batch.

    Args:
        cr_batch: List of CR numbers to process in this browser context.
        session_file: Optional ITSM storage-state JSON path (defaults to
            ``os.getenv("ITSM_SESSION_FILE")`` when not given).

    Returns:
        None. Results are pushed to ``work_detail_queue`` and
        ``relationship_nodes_queue``; logs are pushed to ``glogs``.

    Raises:
        RuntimeError: If the ITSM page cannot be opened, the session is lost,
            two consecutive CR lookups fail, or one or more CRs in the
            batch failed.
        Exception: Other Playwright/ITSM exceptions are logged, pushed to
            ``glogs`` (in ``finally``) and re-raised.
    """
    global glogs
    global relationship_nodes_queue
    global work_detail_queue
    text_contents = None
    thread_page = None
    thread_context = None
    browser = None
    logs = []
    state_path = session_file or os.getenv("ITSM_SESSION_FILE")
    with sync_playwright() as thread_playwright_instance:
        try:
            browser = thread_playwright_instance.chromium.launch(
                headless=False,
                executable_path=pcm.get_browser(),
            )
            thread_context = browser.new_context(storage_state=state_path)
            thread_page, logs = pcm.new_page_opener(thread_context, logs)
            if thread_page is None:
                raise RuntimeError(
                    "Could not open the ITSM change management page"
                )

            if text_contents is None:
                text_contents = pcm.get_service_plus_list(thread_page)

            failed_crs = []
            consecutive_failures = 0
            for cr in cr_batch:
                try:
                    logs = pcm.search_for_cr(thread_page, cr, logs)

                    work_detail_queue.put(
                        pcm.work_detail_table_reader(thread_page, cr)
                    )

                    relationship_nodes_queue.put(
                        pcm.relationship_nodes_handler(thread_page, cr, text_contents)
                    )
                    consecutive_failures = 0
                except Exception as cr_exc:
                    failed_crs.append((cr, cr_exc))
                    consecutive_failures += 1
                    logs.append(
                        f"{_timestamp()} -- CR '{cr}' failed: "
                        f"{type(cr_exc).__name__}: {cr_exc}"
                    )
                    # Try to put the shared search window back into a clean
                    # state before the next CR in this batch.
                    try:
                        pcm.navigate_to_change_management(thread_page)
                    except Exception as recovery_exc:
                        logs.append(
                            f"{_timestamp()} -- Could not recover the ITSM page "
                            f"after CR '{cr}' failed: "
                            f"{type(recovery_exc).__name__}: {recovery_exc}"
                        )
                    if pcm.itsm_session_lost(thread_page):
                        raise RuntimeError(
                            "ITSM session was lost while processing the batch"
                        ) from cr_exc
                    if consecutive_failures >= 2:
                        raise RuntimeError(
                            "Aborting ITSM batch after "
                            f"{consecutive_failures} consecutive CR failure(s)"
                        ) from cr_exc

            if failed_crs:
                raise RuntimeError(
                    f"{len(failed_crs)} CR(s) failed in this batch: "
                    + ", ".join(str(cr) for cr, _ in failed_crs)
                )

        except Exception as e:
            logs.append(
                f"{_timestamp()} -- Exception Occurred "
                f"({e.__class__.__name__}): {e}\n{traceback.format_exc()}"
            )
            raise

        finally:
            if glogs is not None:
                for element in logs:
                    glogs.put(_make_serializable(element))

            if thread_page:
                try:
                    thread_page.close()
                except Exception:
                    pass

            if thread_context:
                # Persist refreshed cookies so the next sequential batch does
                # not reuse an older session id from the login step.
                if state_path:
                    try:
                        thread_context.storage_state(path=state_path)
                    except Exception:
                        pass
                try:
                    thread_context.close()
                except Exception:
                    pass

            if browser:
                try:
                    browser.close()
                except Exception:
                    pass


# def itsm_job_starter(df: pd.DataFrame, runtime:dict, logs: list, timestamp_fn: Callable, user_email: str, task:dict) -> list:
def itsm_job_starter(df: pd.DataFrame, runtime, logs, timestamp_fn, user_email, task):
    """Run ITSM hygiene scraping for ``df``'s CRs under one account session lock.

    Flow:
        1. Extracts unique stripped ``CR No`` values; returns ``logs``
           immediately when none exist.
        2. Splits CRs into batches of 10 via ``bm.main_method``; logs and
           returns ``logs`` if batch creation returns False.
        3. Resolves per-run ``session_file`` via ``pcm.get_itsm_session_file_path(runtime)``
           and acquires ``pcm.itsm_account_lock(user_email)`` for the entire
           login -> batch work -> logout cycle so concurrent runs on the
           same ITSM account cannot invalidate each other's Remedy session.
        4. Calls ``pcm.session_maker`` up to 3 times while it returns
           ``(False, logs)`` without raising. If still not created, resets
           ``runtime["password_required"]`` and ``runtime["otp_required"]``
           to False, sets ``runtime["status"] = "Failed"`` and raises
           ``CustomException("ITSM Session Creation Failed", ...)``.
        5. Runs ``itsm_thread_task(batch, session_file)`` SEQUENTIALLY per
           batch (intentional: all contexts share one BMC Remedy session
           and parallel contexts corrupt the shared search form). Batch
           exceptions are recorded and remaining batches still attempted.
        6. In ``finally`` (still inside the account lock), calls
           ``pcm.session_breaker(runtime=runtime)`` when a session was
           created or a session file exists, and drains ``glogs`` into
           ``logs``. After releasing the lock, raises ``CustomException``
           if any batch failed.

    Args:
        df: CR DataFrame containing ``CR No``.
        runtime: Shared runtime dict (status, auth prompts, run_key).
        logs: Mutable log list.
        timestamp_fn: Timestamp formatting callable.
        user_email: ITSM account email (account-lock key and login user).
        task: Task dict passed to ``session_maker`` (needs ``name``).

    Returns:
        list: The ``logs`` list with batch and worker log entries merged.

    Raises:
        CustomException: On session creation failure (3 non-raising False
            results) or when one or more batches raised.
        Exception: Exceptions raised directly by ``session_maker`` (it
            re-raises on internal failure rather than returning False)
            propagate after ``finally`` session cleanup.
    """
    unique_crs_in_df = df["CR No"].astype(str).str.strip().unique()

    if unique_crs_in_df.size == 0:
        return logs

    batch_creation_success, batches, logs = bm.main_method(unique_crs_in_df.tolist(), logs)

    if not batch_creation_success:
        logs.append("Batch creation failed; aborting ITSM job.")
        return logs

    logs.append(f"Created {len(batches)} batches from {unique_crs_in_df.size} CRs")

    session_file = pcm.get_itsm_session_file_path(runtime)
    batch_failures = []

    # Hold the account lock for the whole login -> work -> logout cycle. Two
    # runs for the same ITSM account would otherwise share one BMC Remedy
    # session and invalidate each other's search form.
    account_label = (
        runtime.get("username") or user_email or "shared ITSM account"
    )
    logs.append(
        f"Waiting for the ITSM session lock ({account_label}) "
        f"---- {timestamp_fn()}"
    )
    with pcm.itsm_account_lock(user_email):
        logs.append(
            f"ITSM session lock acquired ({account_label}) "
            f"---- {timestamp_fn()}"
        )
        session_created = False
        max_attempts = 3
        attempt = 0

        try:
            # Retries only non-raising (False, logs) results; exceptions exit via finally.
            while not session_created and attempt < max_attempts:
                attempt += 1
                logs.append(f"Session creation attempt {attempt}/{max_attempts} ---- {timestamp_fn()}")
                session_created, logs = pcm.session_maker(
                    logs, task, False, runtime, timestamp_fn, user_email
                )

            if not session_created:
                logs.append(f"Failed to create ITSM session after {max_attempts} attempts.")
                # Reset flags so the iframe closes
                runtime["password_required"] = False
                runtime["otp_required"] = False
                runtime["status"] = "Failed"
                raise CustomException(
                    "ITSM Session Creation Failed",
                    f"Could not create session after {max_attempts} attempts."
                )

            # Sequential on purpose: every batch reuses the one Remedy session
            # created above. Parallel contexts made the shared search box
            # read-only and aborted unrelated batches.
            for batch_number, batch in enumerate(batches, start=1):
                logs.append(
                    f"Processing ITSM batch {batch_number}/{len(batches)} "
                    f"({len(batch)} CRs) ---- {timestamp_fn()}"
                )
                try:
                    itsm_thread_task(batch, session_file)
                except Exception as exc:
                    batch_failures.append((batch_number, exc))
                    logs.append(
                        f"ITSM batch {batch_number}/{len(batches)} failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
        finally:
            # Always release the ITSM session, even when a batch failed, so the
            # next run for this account starts from a clean login.
            try:
                if session_created or os.path.exists(session_file):
                    pcm.session_breaker(runtime=runtime)
            finally:
                if glogs is not None:
                    while not glogs.empty():
                        logs.append(glogs.get())

    if batch_failures:
        failed_numbers = ", ".join(str(number) for number, _ in batch_failures)
        raise CustomException(
            "ITSM Batch Failed",
            f"{len(batch_failures)} of {len(batches)} ITSM batch(es) failed "
            f"(batch {failed_numbers}). See the task log for details."
        )

    return logs


def circle_checker(df: pd.DataFrame):
    """Build a per-CR circle presence map in a module global.

    Sets ``cr_to_circle_checker_dictionary`` to
    ``{cr: (circle != "TempNA")}`` from ``df``'s ``CR No`` and ``Circle``
    columns (keys taken from ``df.set_index("CR No")`` values without extra
    stripping). ``TempNA`` is the sentinel filled in by ``run_task`` for
    missing Circle values. Mutates the global dict and returns None; the
    map is not read elsewhere in this module.

    Args:
        df: DataFrame containing ``CR No`` and ``Circle`` columns.
    """
    global cr_to_circle_checker_dictionary
    # df["Circle"] = df["Circle"].where(df["Circle"].notna(), "TempNA")
    # print(f"{df.columns.to_list() = }")
    # print(f"{df.columns.get_loc("Circle") = }")
    # df["Circle"] = df["Circle"].fillna("TempNA")
    
    cr_to_circle_checker_dictionary = {
        cr: (circle != "TempNA") for cr, circle in df.set_index("CR No")["Circle"].to_dict().items()
    }


def cr_pre_hygiene_dictionary_maker():
    """Merge queued ITSM relationship nodes and work details into per-CR dicts.

    Drains ``relationship_nodes_queue`` and ``work_detail_queue`` (each
    item ``(cr, payload)``) into lists. If their lengths match, pairs them
    by list position ``i`` (assuming both queues received items in the same
    CR order) and populates ``cr_itsm_details_dictionary[cr]`` with
    ``"relationship_nodes"`` (empty list when payload is not a list, tuple
    or ndarray) and ``"work_details"``, and
    ``cr_to_relationship_node_count_dictionary[cr]`` with the node count.

    Args: None (uses module-global queues and dictionaries).

    Returns: None. Mutates global dictionaries in place.

    Raises:
        CustomException: If the two queues yielded different numbers of
            items (``" CR Work Details and CR Relationship Details length Mismatch!!"``).
    """
    global relationship_nodes_queue, work_detail_queue
    global cr_itsm_details_dictionary, cr_to_relationship_node_count_dictionary
    
    relationship_nodes_list = []
    work_detail_list = []
    
    while relationship_nodes_queue.qsize() > 0:
        relationship_nodes_list.append(relationship_nodes_queue.get())
    
    while work_detail_queue.qsize() > 0:
        work_detail_list.append(work_detail_queue.get())
    
    if len(relationship_nodes_list) == len(work_detail_list):
        i = 0
        # Pairs queues positionally, assuming identical CR production order.
        while i < len(relationship_nodes_list):
            cr, relationship_nodes = relationship_nodes_list[i]
            if isinstance(relationship_nodes, (list, np.ndarray, tuple)):
                cr_itsm_details_dictionary[cr]["relationship_nodes"] = relationship_nodes
                cr_to_relationship_node_count_dictionary[cr] = len(relationship_nodes)
            else:
                cr_itsm_details_dictionary[cr]["relationship_nodes"] = []
                cr_to_relationship_node_count_dictionary[cr] = 0
            i += 1
        
        i = 0
        while i < len(work_detail_list):
            cr, work_details = work_detail_list[i]
            cr_itsm_details_dictionary[cr]["work_details"] = work_details
            i += 1
            
    
    else:
        raise CustomException(
            " CR Work Details and CR Relationship Details length Mismatch!!",
            "Relationship Nodes and Work Details are not equal in number!!",
        )


def node_count_mismatch_checker(df: pd.DataFrame):
    """Compare planning ``Node Count`` against ITSM relationship node counts.

    Builds ``cr_to_node_count_dictionary`` from stripped ``CR No`` and
    ``Node Count`` converted via ``float`` then ``int`` (later duplicate
    rows for a CR overwrite earlier ones in ``zip``). Sets
    ``nodes_count_remarks_dictionary[cr]`` to True when equal to
    ``cr_to_relationship_node_count_dictionary[cr]`` and False otherwise
    (including CRs missing from the ITSM relationship count map).

    Args:
        df: DataFrame containing ``CR No`` and numeric ``Node Count``
            (callers fill NaN with 0 first).

    Returns: None. Updates module global ``nodes_count_remarks_dictionary``.

    Raises:
        ValueError / TypeError: If ``Node Count`` contains non-numeric text.
    """
    global nodes_count_remarks_dictionary
    global cr_to_relationship_node_count_dictionary
    
    # df["Node Count"] = df['Node Count'].where(df['Node Count'].notna(), 0)
    # df["Node Count"] = df['Node Count'].fillna(0)
    
    cr_to_node_count_dictionary = dict(
        zip(
            df["CR No"].astype(str).str.strip(),
            df["Node Count"].astype(float).astype(int)
        )
    )
    
    nodes_count_remarks_dictionary = {
        cr: (cr_to_node_count_dictionary[cr] == cr_to_relationship_node_count_dictionary[cr]) 
        if cr in cr_to_relationship_node_count_dictionary 
        else False 
        for cr in cr_to_node_count_dictionary.keys()
    }   


def node_counts_remarks_maker(cr: str):
    """Return display text for a CR's node-count comparison result.

    Args:
        cr: CR number key (looked up directly without stripping).

    Returns:
        str: ``"Valid"`` when ``nodes_count_remarks_dictionary[cr]`` is True,
        ``"Invalid"`` when False, or ``"Cannot Determine"`` when ``cr`` is
        absent from the dictionary.
    """
    global nodes_count_remarks_dictionary
    
    if cr in nodes_count_remarks_dictionary:
        return "Valid" if nodes_count_remarks_dictionary[cr] else "Invalid"
    else:
        return "Cannot Determine"


def datetime_check(row: pd.Series, start_datetime: pd.Timestamp, end_datetime: pd.Timestamp):
    """
    This function checks the given row of a dataframe for validity of a date-time value.
   
    Parameters:
        row (pd.Series): A row from a dataframe.
        start_datetime (pd.Timestamp): The start datetime for the date-time value.
        end_datetime (pd.Timestamp): The end datetime for the date-time value.
        
    Returns:
        bool: True if the row contains a valid date-time value, False otherwise.    
    """
    # print(f"{row['CR No'] = }")
    ts = row["Scheduled Start Date+"]
    if pd.isna(ts):
        return False
    ts = pd.Timestamp(ts)
    print(f"{ts = }")
    return start_datetime < ts < end_datetime


def file_reader_and_checker(
    raw_planning_sheet_df: pd.DataFrame, 
    runtime: dict, 
    logs: list, 
    selected_date:datetime 
) -> Tuple[pd.DataFrame, "np.ndarray", list]:
    """Run pre-checks removing CRs outside the night maintenance window.

    Sets ``runtime["status"] = "Performing pre-checks"``. Defines the window
    as strictly between ``selected_date`` at 21:00 and ``selected_date + 1``
    day at 06:00, and checks each row's ``Scheduled Start Date+`` via
    ``datetime_check`` (end-date column is not checked). Removes all rows
    belonging to any CR that has an out-of-window row. On success sets
    ``runtime["status"] = "Pre-checks completed"``.

    Known behavior: when out-of-window rows are found, their unique CR
    numbers are assigned to local variable ``cr_arrays_with_problem``
    (plural), while the returned value is ``cr_array_with_problem``
    (singular), which stays the initially created empty ``np.array``.
    Therefore the returned CR array is ALWAYS empty even though
    ``raw_planning_sheet_df`` is filtered.

    Args:
        raw_planning_sheet_df: Candidate CR rows to filter.
        runtime: Shared runtime dict updated with pre-check statuses.
        logs: Mutable log list for exception tracebacks.
        selected_date: Night start ``datetime`` (21:00 anchor).

    Returns:
        Tuple[pd.DataFrame, np.ndarray, list]:
        ``(filtered_df, empty_problem_cr_array, logs)``.

    Raises:
        Exception: Appends traceback details to ``logs`` and re-raises any
            error (e.g. missing ``Scheduled Start Date+`` column).
    """
    runtime["status"] = "Performing pre-checks"
    try:
        # raw_planning_sheet_df = raw_planning_sheet_df.loc[
        #     raw_planning_sheet_df["Planning Status"].astype(str).str.strip().str.lower().isin(['planned'])
        # ]
        
        # print(f"{raw_planning_sheet_df = }")

        start_datetime = pd.Timestamp(selected_date.replace(hour=21, minute=0, second=0, microsecond=0))
        end_datetime = pd.Timestamp((selected_date + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0))
        # print(f"{start_datetime = }")
        # print(f"{end_datetime = }")
        df_with_datatime_problem = raw_planning_sheet_df.loc[
            ~raw_planning_sheet_df.apply(lambda row: datetime_check(row, start_datetime, end_datetime), axis=1)
        ]

        print(f"{df_with_datatime_problem =}")
        
        # Returned unchanged: non-empty matches below use plural variable name.
        cr_array_with_problem = np.array([], dtype=str)
        
        if df_with_datatime_problem.shape[0] > 0:
            cr_arrays_with_problem = df_with_datatime_problem["CR No"].astype(str).str.strip().unique()
            raw_planning_sheet_df = raw_planning_sheet_df.loc[
            (
                ~raw_planning_sheet_df["CR No"].astype(str).str.strip().isin(cr_arrays_with_problem)
            )]

        # print(f'{bpms_planning_sheet_df = }')
    
    except Exception as e:
        logs.append(
            (   
                f"Exception: {e.__class__.__name__}\n"
                f"{traceback.format_exc()}\n"
                f"{e}"
            )
        )
        raise 
    
    runtime["status"] = "Pre-checks completed"
    print(f"\nraw_planning_sheet_df = \n{raw_planning_sheet_df}")
    return raw_planning_sheet_df, cr_array_with_problem, logs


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
    """Execute Task 2 ("CR Hygiene Checks (Non-BPMS)") end to end.

    Flow:
        1. Resets ``runtime`` flags (``status="Running"``, ``download_ready=False``,
           password/OTP flags and values cleared while keeping the existing
           ``Event`` objects from ``make_runtime()``), and creates fresh
           module-global queues (``glogs``, ``relationship_nodes_queue``,
           ``work_detail_queue``) and lookup dictionaries (note ``glogs``
           is assigned a Queue twice).
        2. Resolves ``parsed_date``, ``primary_region(regions)`` and
           ``selected_region_keys`` from the original ``regions`` argument
           (so when ``regions`` is None, ``selected_region_keys`` is ``[]``
           and no region filter is applied to ``selected_data_df``). Builds
           ``selected_data_df`` from active ``SelectedDateTable`` rows for
           ``execution_date == parsed_date + 1 day`` via
           ``ed.selected_date_df_maker``. If none exist, deletes all rows
           from ``SelectedDateTable``, queries active ``MasterCRDatabase``
           for that execution date, and returns an HTTP 400 ``JsonResponse``
           if still empty; otherwise bulk-creates ``SelectedDateTable``
           rows atomically on ``default`` and reloads them.
        3. Filters ``selected_data_df`` to ``Planning Status == "planned"``,
           ``BPMS CR (Yes/No) == "no"`` (normalised via ``ed._norm_series``),
           CRs whose ``CRWiseStatus.CR_Hygiene_Checks`` (built by
           ``ed.cr_wise_status_df_maker``) is not ``"success"``, and
           ``selected_region_keys`` (case-insensitive) when non-empty.
        4. Calls ``file_reader_and_checker`` (sets ``runtime["status"]`` to
           ``"Performing pre-checks"`` then ``"Pre-checks completed"``) and
           loops over ``crs_with_problem`` to set ``"Failed"`` status.
           Because of that helper's return-variable bug, ``crs_with_problem``
           is always empty so those ``"Failed"`` writes never execute.
        5. When ``filtered_df`` is non-empty: sets ``runtime["status"]``
           back to ``"Running"``, fills ``Circle`` NaN with ``"TempNA"`` and
           ``Node Count`` NaN with 0, runs ``itsm_job_starter`` (headed
           Playwright ITSM login, sequential batches, logout via
           ``pcm.session_breaker``), calls ``cr_pre_hygiene_dictionary_maker``,
           then runs four concurrent ``Thread``s joined before continuing:
           ``interdomain_kpi_activity_name_interdomain_kpi_required_check``,
           ``circle_checker``, ``node_count_mismatch_checker`` and
           ``plan_files_cr_hygiene``. Finally calls
           ``validation_summary_writer_and_planning_sheet_updater`` to
           write per-region workbooks, update planning sheets and persist DB
           results (per-CR ``CRWiseStatus`` ``"Success"`` / ``"Unsuccess"``).

    Runtime status values:
        Starts at ``"Running"``; becomes ``"Performing pre-checks"`` and
        ``"Pre-checks completed"`` inside ``file_reader_and_checker``; set
        back to ``"Running"`` before ITSM checks; may be updated by
        ``pcm`` login helpers (password/OTP prompts via ``runtime`` flags);
        ``"Failed"`` on session-creation failure inside ``itsm_job_starter``
        or by ``views._runner`` when any exception escapes. On normal exit
        the returned dict carries ``"Completed"`` and ``views._runner``
        assigns it to ``runtime["status"]`` (and publishes region status).

    Playwright / ITSM usage:
        Uses ``pcm.session_maker`` (which internally uses ``itsm_logger``)
        to create one storage-state session file per run, then
        ``itsm_thread_task`` opens one headed Chromium context per batch of
        up to 10 CRs reusing that storage state to read work details and
        relationship nodes, and logs out once via ``pcm.session_breaker``.

    File writes:
        Updates ``Standard_Planning_Sheet.xlsx`` per region (sheet
        ``Planning_Sheet``) and writes ``CR_Hygiene_Checks_<region>.xlsx``
        (sheet ``Non_BPMS_CR_Hygiene_Checks``) for each selected region
        (or ``"all"`` when ``selected_region_keys`` is empty), only when
        ``filtered_df`` has rows.

    Args:
        request: Django request (interface compatibility; unused here).
        task: Task dict with ``name`` used for logs and return message.
        runtime: Per-run runtime dict mutated in place.
        GLOBAL_LOGS: Log list (defaults to a new list when falsy).
        timestamp_fn: Timestamp callable (defaults to ``_timestamp``).
        selected_date: Selected night date string (parsed via dateutil).
        user_email: ITSM account email.
        user_name: Accepted for interface compatibility; unused here.
        regions: Selected regions iterable (None means no region filter on
            input CRs, primary region ``"all"`` for return path, and
            ``["all"]`` fallback inside the summary writer).

    Returns:
        JsonResponse | dict:
        - ``JsonResponse({"ok": False, "message": "No CR found for the selected date."}, status=400)``
          when no active ``MasterCRDatabase`` rows exist for the execution
          date. (When run via ``dashboard.views._runner``, any non-dict
          result is normalised to ``{"status": "Completed", "download_ready": False}``.)
        - Otherwise a dict ``{"status": "Completed", "message": ...,
          "download_ready": True, "download_name": <summary path for primary_region>,
          "counts": {}}``. Note ``download_ready`` is True on normal exit
          even if ``filtered_df`` was empty after pre-checks (in which case
          no summary files were written by this run).

    Raises:
        CustomException: From ``itsm_job_starter`` (session or batch failure)
            or ``cr_pre_hygiene_dictionary_maker`` (queue count mismatch).
        Exception: Propagates other ITSM, Excel or database exceptions.
    """
    global glogs
    global relationship_nodes_queue
    global work_detail_queue
    global cr_to_relationship_node_count_dictionary
    global cr_itsm_details_dictionary
    global work_details_cr_hygiene_dictionary
    global nodes_count_remarks_dictionary
    global interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary
    global cr_to_circle_checker_dictionary

    GLOBAL_LOGS = GLOBAL_LOGS or []
    timestamp_fn = timestamp_fn or _timestamp

    runtime["status"] = "Running"
    runtime["download_ready"] = False
    
    # Password/OTP events are created once by make_runtime(); do not replace
    # them here or a stale submitted form could set an event nobody waits on.
    runtime["password_required"] = False
    runtime["password"] = None
    runtime["otp_required"] = False
    runtime["otp"] = None

    relationship_nodes_queue = Queue()
    work_detail_queue = Queue()
    glogs=Queue()

    cr_itsm_details_dictionary = defaultdict[Any, dict](dict)
    cr_to_relationship_node_count_dictionary = defaultdict[Any, int](int)
    work_details_cr_hygiene_dictionary = defaultdict[Any, dict](dict)
    nodes_count_remarks_dictionary = defaultdict[Any, bool](bool)
    interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary = defaultdict[Any, dict](dict)
    cr_to_circle_checker_dictionary = defaultdict[Any, bool](bool)
    glogs=Queue()


    playwright = None
    browser=None
    context = None
    page = None

    parsed_date = dp.parse(selected_date)
    region_name = primary_region(regions)
    selected_region_keys = selected_region_names(regions)

    if regions is not None:
        regions = [str(region).upper() for region in regions]

    else:
        regions = ["NORTH", "SOUTH", "EAST", "WEST"]

    selected_data_df = pd.DataFrame()

    selected_date_data = SelectedDateTable.objects.filter(execution_date=parsed_date + timedelta(days=1), is_active=True).values(*settings.SELECTED_DATE_TABLE_FIELDS)
    
    # print(selected_date_data)
    
    if selected_date_data:
        selected_data_df = ed.selected_date_df_maker(selected_date_data)
    
    else:
        # print("Line No. 793")
        # Clears the whole SelectedDateTable cache before rebuilding for this date.
        SelectedDateTable.objects.all().delete()
        objects = MasterCRDatabase.objects.filter(execution_date=parsed_date + timedelta(days=1), is_active=True).values(*settings.SELECTED_DATE_TABLE_FIELDS)
        # print(f"{objects = }")
        if len(objects) == 0:
            return JsonResponse({"ok": False, "message": "No CR found for the selected date."}, status=400)

        else:
            valid_fields = {f.name for f in SelectedDateTable._meta.get_fields()}

            model_instances = [
                SelectedDateTable(**{k: v for k, v in data.items() if k in valid_fields})
                for data in objects
            ]

            # print(f"{model_instances = }")

            with transaction.atomic(using='default'):
                SelectedDateTable.objects.using('default').bulk_create(model_instances)
                # transaction.on_commit(lambda: sync_replica_task(), using='default')

            selected_date_data = SelectedDateTable.objects.filter(execution_date=parsed_date + timedelta(days=1), is_active=True).values(*settings.SELECTED_DATE_TABLE_FIELDS)
            # print(f"{selected_date_data = }")
        selected_data_df = ed.selected_date_df_maker(selected_date_data)
    
    # print(selected_data_df.columns)
    # print(f"{'CRQ000005570931' in list(selected_data_df['CR No'].astype(str).str.strip()) = }")
    
    cr_wise_status_df = ed.cr_wise_status_df_maker(parsed_date)
    # cr_wise_status_df = cr_wise_status_df.where(~pd.notna(cr_wise_status_df["CR_Hygiene_Checks"]), "")
    cr_wise_status_df["CR_Hygiene_Checks"].fillna("", inplace=True)
    cr_wise_status_df = cr_wise_status_df.loc[
        cr_wise_status_df["CR_Hygiene_Checks"].astype(str).str.lower().str.strip() != 'success'
    ]
    # print(f"\n\ncr_wise_status_df = \n{cr_wise_status_df[['cr_no', 'CR_Hygiene_Checks']]}\n")
    # print(f"{selected_data_df.columns = }\n\n")
    # print(f"{selected_data_df['Planning Status'].unique()}")
    # print(f"{cr_wise_status_df["cr_no"].astype(str).str.strip().tolist() = }")
    # print(f"{selected_data_df.loc[selected_data_df['Planning Status'].astype(str).str.strip().astype(str).str.lower() == 'planned']["CR No"].tolist() = }\n")
    # print(f"{selected_data_df.loc[selected_data_df['Planning Status'].astype(str).str.strip().astype(str).str.lower() == 'planned']["BPMS CR (Yes/No)"].tolist() = }\n")
    # print(f"{selected_data_df.loc[selected_data_df['CR No'].astype(str).str.strip().isin(cr_wise_status_df['cr_no'].astype(str).str.strip().tolist())]["CR No"].tolist() =  }\n\n")

    # print(f"\n\nselected_data_df[['CR No', 'Planning Status', 'BPMS CR (Yes/No)']]=\n{(selected_data_df.loc[selected_data_df['is_active'].astype(str).str.strip().str.lower() == 'true'])[['CR No', 'Planning Status', 'BPMS CR (Yes/No)']]}\n")
    # print(f"\n\nselected_data_df['Planning Status'].unique()\n {selected_data_df['Planning Status'].unique()}")
    # print(f"\n\nselected_data_df['CR No'].unique()\n {selected_data_df['CR No'].unique()}\n")
    # print(f"\n\ncr_wise_status_df['cr_no'].unique()\n {cr_wise_status_df['cr_no'].unique()}\n")
    # print(f"\n\nselected_data_df.loc[selected_data_df['CR No'] == 'CRQ000005570931'][['CR No', 'Planning Status']] = {selected_data_df.loc[selected_data_df['CR No'] == 'CRQ000005570931'][['CR No', 'Planning Status']]}\n")
    # import numpy as np
    # # print(f"np.setdiff1d(selected_data_df['CR No'].unique(), cr_wise_status_df['cr_no'].unique()) = \n{np.intersect1d(np.array(selected_data_df['CR No'].unique()), np.array(cr_wise_status_df['cr_no'].unique()))}\n\n")
    # print(f"\nselected_data_df['Planning Status'].astype(str).str.strip().astype(str).str.lower() == 'planned']=\n\n{list(selected_data_df.loc[selected_data_df['Planning Status'].astype(str).str.strip().astype(str).str.lower() == 'planned']['CR No'])}")
    # print(f"\nselected_data_df['BPMS CR (Yes/No)'].astype(str).str.strip().astype(str).str.lower() == 'no']=\n\n{list(selected_data_df.loc[selected_data_df['BPMS CR (Yes/No)'].astype(str).str.strip().astype(str).str.lower() == 'no']['CR No'])}")
    # print(
    #     f"np.intersect1d(\
    #     np.array(selected_data_df.loc[selected_data_df['Planning Status'].astype(str).str.strip().astype(str).str.lower() == 'planned']['CR No']),\
    #     np.array(selected_data_df.loc[selected_data_df['BPMS CR (Yes/No)'].astype(str).str.strip().astype(str).str.lower() == 'no']['CR No']))=\n\
    #     {
    #         np.intersect1d(
    #     np.array(selected_data_df.loc[selected_data_df['Planning Status'].astype(str).str.strip().astype(str).str.lower() == 'planned']['CR No']),
    #     np.array(selected_data_df.loc[selected_data_df['BPMS CR (Yes/No)'].astype(str).str.strip().astype(str).str.lower() == 'no']['CR No']))
    #     }"
    # )
    # selected_data_df = selected_data_df.loc[
    #     (
    #         (
    #             selected_data_df["Planning Status"].astype(str).str.strip().astype(str).str.lower() == 'planned'
    #         )
    #         & 
    #         (
    #             selected_data_df["BPMS CR (Yes/No)"].astype(str).str.strip().astype(str).str.lower() == 'no'
    #         )
    #     )
    # ]
    planning_status_norm = ed._norm_series(selected_data_df["Planning Status"])
    bpms_cr_norm = ed._norm_series(selected_data_df["BPMS CR (Yes/No)"])
    selected_data_df = selected_data_df.loc[
        planning_status_norm.eq("planned") & bpms_cr_norm.eq("no")
    ]

    to_be_filter_crs = list(cr_wise_status_df["cr_no"].astype(str).str.strip().unique())
    # print(f"\n\nto_be_filter_crs = \n{to_be_filter_crs}\n")
    # print(f"selected_data_df_crs=\n{selected_data_df['CR No'].tolist()}\n")

    selected_data_df = selected_data_df.loc[
        selected_data_df["CR No"].astype(str).str.strip().isin(to_be_filter_crs)
    ]

    # Only the selected regions participate in this run; each region's CRs are
    # written to their own status file later.
    if selected_region_keys:
        selected_data_df = selected_data_df.loc[
            selected_data_df["Region"]
            .astype(str)
            .str.strip()
            .str.lower()
            .isin(selected_region_keys)
        ]

    # print(f"{selected_data_df = }\n\n")

    filtered_df, crs_with_problem, GLOBAL_LOGS = file_reader_and_checker(selected_data_df, runtime, GLOBAL_LOGS, parsed_date)

    # print(f"\nfiltered_df = \n{filtered_df}")
    

    if len(crs_with_problem) > 0:
        for cr in crs_with_problem:
            cr_wise_status_modifier_update_func(cr, "Failed")
    
    if filtered_df.shape[0] > 0:
        runtime["status"] = "Running"

        filtered_df["Circle"] = filtered_df["Circle"].fillna("TempNA")
        filtered_df["Node Count"] = filtered_df["Node Count"].fillna(0)    
        
        GLOBAL_LOGS=itsm_job_starter(filtered_df, runtime, GLOBAL_LOGS, timestamp_fn, user_email, task)
        cr_pre_hygiene_dictionary_maker()

        inter_domain_checks_thread = Thread(
            target = interdomain_kpi_activity_name_interdomain_kpi_required_check, 
            args=(filtered_df,)
        )

        inter_domain_checks_thread.start()            

        circle_checker_thread = Thread(
            target=circle_checker,
            args=(filtered_df,)
        )

        circle_checker_thread.start()            

        node_count_mismatch_thread = Thread(
            target= node_count_mismatch_checker,
            args=(filtered_df,)
        )

        node_count_mismatch_thread.start()            

        plan_files_cr_hygiene_thread = Thread(
            target=plan_files_cr_hygiene,
        )
        
        plan_files_cr_hygiene_thread.start()
        
        
        # kpi_and_test_plan_thread.join()
        inter_domain_checks_thread.join()
        circle_checker_thread.join()
        node_count_mismatch_thread.join()
        plan_files_cr_hygiene_thread.join()

        GLOBAL_LOGS = validation_summary_writer_and_planning_sheet_updater(
            filtered_df, GLOBAL_LOGS, parsed_date, selected_region_keys
        )

    return {
        "status": "Completed",
        "message": f"{task['name']} completed successfully.",
        "download_ready": True,
        "download_name": str(
            format_env_path("CR_HYGIENE_CHECKS_FILE", task_date_label(2, parsed_date), region_name)
        ),
        "counts": {},
    }
