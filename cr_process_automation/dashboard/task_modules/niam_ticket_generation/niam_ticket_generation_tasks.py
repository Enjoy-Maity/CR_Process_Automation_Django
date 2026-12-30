"""Raise NIAM Tickets automation (task 9, ``Raise NIAM Tickets``).

Raises NIAM access requests in the NIAM ServiceNow portal
(``airtel.service-now.com``) with Playwright for pending rows on the NIAM
Template Database page, writes each row's result (RITM number or failure
reason/status) back to ``NIAMTicketGenerationTable``, and exports the styled
RITM Output workbook for download. Never uses ITSM and never overwrites the
RITM Input workbook.

Inputs:
    ``selected_date`` (night date; NIAM access window starts at 22:00 that
    night and CRs execute ``night + 1 day``), ``regions`` (``primary_region``
    sets module-global ``active_region``, which selects the output workbook
    folder), ``NIAMTicketGenerationTable`` rows for the night's 22:00 access
    window still lacking a raised status (filtered by ``pre_checks``), and
    per-run browser storage state at
    ``settings.MEDIA_ROOT/niam_sessions/niam_session_<run_key>.json`` (exported
    in ``os.environ["NIAM_SESSION_FILE"]``). Credentials are the user's saved
    NIAM OLM ID/password loaded by ``pcm.niam_session_maker`` for
    ``request.user.username`` (or ``user_name`` fallback), with Microsoft
    Authenticator sign-in state surfaced through ``runtime`` notice fields.

Outputs (files written):
    ``RITM Output_PS_Core_<dd_Mon_yyyy>.xlsx`` at ``get_niam_output_path_for``
    under ``HOST_DOWNLOAD_FOLDER/<dd_Mon_yyyy>/NIAM_Excel_files/<active_region>/``
    (``views._runner`` subsequently fans task 9's output file out to every
    selected region via ``publish_region_output``). Sheet ``RITM Data Table``
    holds the 24 RITM columns (including ``NIAM Ticket Status``) plus
    ``Failure Reason`` (25 columns), styled with a yellow ``FFD966`` header,
    green/red status-cell highlights (literal ``"success"`` vs failure words),
    borders, widths and frozen header. A per-run NIAM session storage-state JSON
    file is written under ``MEDIA_ROOT/niam_sessions/``.

Side effects:
    Launches a Playwright login browser (up to 3 login attempts, aborting early
    on credential errors, showing ``runtime`` alerts on failure) and up to 3
    Chromium worker threads (row-index batches of 3 from ``cbm.main_method``)
    calling ``pcm.niam_tt_raiser``. Updates ``NIAMTicketGenerationTable``
    ``niam_ticket_status`` and ``failure_reason`` on the ``default`` DB inside
    atomic blocks. Calls ``pcm.niam_session_breaker`` to clean up the session
    file, sets ``os.environ["NIAM_SESSION_FILE"]`` (process-wide env var for
    this run), resets ``runtime`` auth/notice/alert/status keys and appends to
    logs. Ticket failures for individual rows do not fail the task.
"""

import os
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from queue import Queue
from threading import Event
from typing import AnyStr, List, Optional, Tuple, Union

import dateutil.parser as dp
import pandas as pd
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from playwright.sync_api import sync_playwright

import dashboard.task_modules.dependencies.batch_methods as cbm
from dashboard.models import NIAMTicketGenerationTable
from dashboard.utils.niam_paths import niam_output_path_for, niam_template_path_for
from dashboard.utils.niam_excel_formatting import style_niam_output_sheet
from dashboard.utils.region_paths import DEFAULT_REGION, primary_region
from dashboard.task_modules.dependencies import playwright_common_methods_ as pcm
from dashboard.task_modules.dependencies.extra_dependencies import (
    NIAM_COLUMN_TO_FIELD_MAPPING,
    NIAM_DATETIME_FIELDS,
    niam_ticket_generation_df_maker,
)
from dashboard.views import _timestamp

glogs = Queue()
queue_ = Queue()
sr_or_change_index = 0
GENERATE_NIAM_TICKET_TASK_ID = 9

# Field name -> display column, used to normalise DB rows before writing the
# RITM Output workbook.
_FIELD_TO_NIAM_COLUMN = {v: k for k, v in NIAM_COLUMN_TO_FIELD_MAPPING.items()}

# The output workbook keeps the same RITM columns as the input template plus
# the raising result columns.
NIAM_OUTPUT_COLUMNS = list(NIAM_COLUMN_TO_FIELD_MAPPING) + ["Failure Reason"]

# Set by run_task; this module is loaded fresh for every run.
active_region = DEFAULT_REGION


def get_niam_workbook_path_for(date_: datetime, region=None) -> Path:
    """Canonical input-template workbook for a night and region.

    Wraps ``niam_template_path_for`` with ``region or active_region``
    (``active_region`` defaults to ``"all"`` and is set to
    ``primary_region(regions)`` in ``run_task``). Task 9 does not write or modify
    this input workbook; only its path helpers use it (and legacy commented code).

    Args:
        date_: Night date for the ``%d_%b_%Y`` label.
        region: Optional region override.

    Returns:
        Path: Full ``RITM Input_PS_Core_<label>.xlsx`` path (not created here).
    """
    return niam_template_path_for(
        date_,
        region=region or active_region,
    )


def get_niam_output_path_for(date_: datetime, region=None) -> Path:
    """Result workbook for one night and region.

    Wraps ``niam_output_path_for`` with ``region or active_region``, returning
    ``<HOST_DOWNLOAD_FOLDER>/<dd_Mon_yyyy>/NIAM_Excel_files/<safe_region>/RITM
    Output_PS_Core_<dd_Mon_yyyy>.xlsx``. Path only: no directory is created.

    Args:
        date_: Night date for the ``%d_%b_%Y`` label.
        region: Optional region override.

    Returns:
        Path: Full RITM Output workbook path.
    """
    return niam_output_path_for(date_, region=region or active_region)


def thread_task(
    index_batch: List[AnyStr],
    df: pd.DataFrame,
    session_file: Union[str, os.PathLike, None] = None,
    headless_var: bool = False,
    ):
    """Worker: raise NIAM tickets on ServiceNow for a batch of DataFrame positions.

    Launches Chromium (``headless=headless_var``, executable ``pcm.get_browser()``)
    with storage state from ``session_file`` or ``NIAM_SESSION_FILE`` and opens the
    NIAM start page via ``pcm.niam_new_page_opener``. For each ``index`` in
    ``index_batch`` (positional row numbers into ``df``), converts ``df.iloc[index]``
    to a dict and calls ``pcm.niam_tt_raiser(df_dict, page)``, placing its returned
    ``(cr, result_dict)`` tuple on the module-level ``queue_``. ``result_dict`` maps
    each access type (``Access Type`` split on ``"and"`` inside ``niam_tt_raiser``)
    to the raised RITM number or ``"Failure"`` and may include ``"Failure Reason"``.
    A per-row exception enqueues ``(cr, {access_type or "Unknown": "Failure",
    "Failure Reason": str(e)})`` and continues with the rest of the batch. Outer
    loop errors are caught and logged rather than re-raised. ``finally`` drains
    local ``logs`` into ``glogs``, closes page/context/browser, stops Playwright
    and sets the local ``stop_event``.

    Args:
        index_batch: List of integer positional indices into ``df``.
        df: NIAM rows DataFrame containing ``SR OR CHANGE NO`` (located via global
            ``sr_or_change_index``) and RITM form fields.
        session_file: NIAM storage-state JSON path (default ``NIAM_SESSION_FILE``).
        headless_var: Launch Chromium headless when True (False from ``run_task``).

    Returns:
        None: Results and logs are delivered through ``queue_`` and ``glogs``.
    """
    global queue_, sr_or_change_index, glogs

    stop_event = Event()
    session_file = session_file or os.getenv("NIAM_SESSION_FILE")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=headless_var,
            executable_path=pcm.get_browser(),
            timeout=15000
        )

        logs = []

        context = browser.new_context(
            storage_state=str(session_file)
            )
        
        page, logs = pcm.niam_new_page_opener(context, logs)

        try:
            i = 0
            while i < len(index_batch):
                # niam_node_names = []
                # output_dict = {}
                # index_batch holds positional row indices into df, not CR numbers.
                index = index_batch[i]
                cr = df.iloc[index, sr_or_change_index]
                access_type = ""
                try:
                    
                    df_dict = df.iloc[index].to_dict()
                    # output_dict = {
                    #     "Activity Title": str(row_dict["Activity Title"]),
                    #     "Circle": User_Type,
                    #     "Change Responsible": Requested_For_email,
                    #     "Request For": Request_For,
                    #     "Activity Name": NIAM_Activity_Name,
                    #     "Project Name": NIAM_Project_Name,
                    #     "Execution Location": Execution_Location,
                    #     "Execution Date": str(SR_CR_Start_Date_Time)
                    # }
                    # niam_node_names = df_dict["NIAM Node Name"]
                    access_type = str(df_dict.get('Access Type', '') or '').strip()

                    message_string = (
                        f"Working on raising ticket for {df.iloc[index, sr_or_change_index]}"
                    )

                    queue_.put(pcm.niam_tt_raiser(df_dict, page))

                    logs.append(
                        message_string
                    )
                except Exception as e:
                    # Keep access_type on failure so niam_database_updater matches the right row.
                    queue_.put(
                        (
                            cr,
                            # niam_node_names,
                            {(access_type or "Unknown"): "Failure",
                             "Failure Reason": f"{e.__str__().strip()}",
                            },
                            # output_dict
                        )
                    )
                    logs.append(
                        f"Exception occurred ({e.__class__.__name__})!!\n"
                        f"{traceback.format_exc()}\n\n{e}"
                    )
                i += 1
        
        except Exception as e:
            logs.append(
                f"Exception occurred ({e.__class__.__name__})!!\n"
                f"{traceback.format_exc()}\n\n{e}"
            )

        finally:
            if glogs:
                while len(logs) > 0:
                    glogs.put(logs.pop(0))

            if page:
                page.close()

            if context:
                context.close()

            if browser:
                browser.close()

            if playwright:
                playwright.stop()
                del playwright

            stop_event.set()


def niam_database_updater(results_list: List[Tuple[str, dict]], _date: datetime = datetime.now()):
    """Write the raising results back to NIAMTicketGenerationTable.

    ``results_list`` holds ``(cr, {access_type: status, "Failure Reason": ...})``
    tuples produced by ``thread_task``. A CR may have been raised for more than
    one access type, so every access type in the dict is applied.

    Queries on ``"default"`` by ``sr_or_change_number__iexact=str(cr).strip()``
    and, when ``day`` is truthy, restricts to rows where
    ``niam_access_start_date_time__date == day`` OR ``execution_date ==
    day + timedelta(days=1)`` (so earlier nights for the same CR are untouched).
    Inside ``transaction.atomic()`` updates each non-empty access-type key other
    than ``"failure reason"`` (case-insensitive comparison for skipping the key)
    against rows matching ``access_type__iexact=access_key`` OR
    ``access_type__icontains=access_key`` (the containment branch matches combined
    ``"ADMIN and READWRITE"`` rows). Sets ``niam_ticket_status`` to the mapped
    status/RITM string (stripped) and ``failure_reason`` to the shared string for
    that result dict.

    Args:
        results_list: List of ``(cr, access_type_status_dict)`` tuples.
        _date: Night date used for scoping (default ``datetime.now()`` bound at
            import time; ``run_task``/``output_df_maker`` pass it explicitly).

    Returns:
        None.

    Raises:
        Exception: Database errors roll back the atomic block and propagate.
    """
    day = _date.date() if isinstance(_date, datetime) else _date

    for cr, access_type_dict in results_list:
        failure_reason = str(access_type_dict.get("Failure Reason", "") or "")

        base = NIAMTicketGenerationTable.objects.using("default").filter(
            sr_or_change_number__iexact=str(cr).strip()
        )
        if day:
            # Scope to this night's rows: they either carry the 22:00 access
            # start of the night, or execute the following day.
            base = base.filter(
                Q(niam_access_start_date_time__date=day)
                | Q(execution_date=day + timedelta(days=1))
            )

        with transaction.atomic():
            for access_type, status in access_type_dict.items():
                if str(access_type).strip().lower() == "failure reason":
                    continue
                access_key = str(access_type).strip()
                if not access_key:
                    continue

                # Match a split ("ADMIN", "READWRITE") row exactly, and also a
                # combined ("ADMIN and READWRITE") row via containment.
                base.filter(
                    Q(access_type__iexact=access_key)
                    | Q(access_type__icontains=access_key)
                ).update(
                    niam_ticket_status=str(status or "").strip(),
                    failure_reason=failure_reason,
                )


def _niam_output_dataframe(_date: datetime) -> pd.DataFrame:
    """DB rows for the night, in RITM column order, with result columns.

    Loads rows via ``niam_ticket_generation_df_maker(_date=_date)`` (rows whose
    ``niam_access_start_date_time`` date equals ``_date.date()`` and hour is 22),
    returning an empty DataFrame with ``NIAM_OUTPUT_COLUMNS`` when the helper does
    not return a non-empty DataFrame. Renames ``failure_reason`` to ``"Failure
    Reason"`` (``niam_ticket_generation_df_maker`` only maps columns in
    ``NIAM_COLUMN_TO_FIELD_MAPPING``, which excludes ``failure_reason``).
    Converts ``NIAM_DATETIME_FIELDS`` columns via ``pd.to_datetime``
    and renders timezone-aware datetimes in ``Asia/Kolkata`` as naive wall-clock
    values for openpyxl, fills any missing output columns with ``""``, selects
    ``NIAM_OUTPUT_COLUMNS`` (25 columns: 24 mapped RITM columns including
    ``NIAM Ticket Status``, plus ``Failure Reason``) and sorts by numeric
    ``SL. No`` ascending (non-numeric/NaN last, ``reset_index(drop=True)``).

    Args:
        _date: Night date selecting the 22:00 access window rows.

    Returns:
        pd.DataFrame: Sorted frame in ``NIAM_OUTPUT_COLUMNS`` order.
    """
    df = niam_ticket_generation_df_maker(_date=_date)
    if not isinstance(df, pd.DataFrame) or df.empty:
        return pd.DataFrame(columns=NIAM_OUTPUT_COLUMNS)

    df = df.rename(columns={"failure_reason": "Failure Reason"})

    # Normalise datetime columns for Excel (aware -> naive IST wall clock,
    # otherwise openpyxl refuses to write timezone-aware values).
    for field_name in NIAM_DATETIME_FIELDS:
        column = _FIELD_TO_NIAM_COLUMN.get(field_name)
        if not column or column not in df.columns:
            continue
        series = pd.to_datetime(df[column], errors="coerce")
        if getattr(series.dt, "tz", None) is not None:
            series = series.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        df[column] = series

    for column in NIAM_OUTPUT_COLUMNS:
        if column not in df.columns:
            df[column] = ""
    df = df[NIAM_OUTPUT_COLUMNS]

    # Numeric sort avoids 1, 10, 2 lexicographic order; non-numeric values sort last.
    if "SL. No" in df.columns:
        df = df.sort_values(
            "SL. No",
            key=lambda s: pd.to_numeric(s, errors="coerce"),
            na_position="last",
        )
    return df.reset_index(drop=True)


def output_df_maker(_date: datetime = datetime.now()):
    """Drain the result ``queue_`` into the database and build the output DataFrame.

    Pops all items currently in module-level ``queue_`` (non-blocking via
    ``Queue.empty()`` loop). If any ``(cr, access_type_dict)`` results were
    collected, persists them first with ``niam_database_updater(all_results,
    _date)`` so that the subsequent ``_niam_output_dataframe(_date)`` database
    read includes the new RITM numbers and failure reasons.

    Args:
        _date: Night date passed to both the DB updater and output frame builder
            (default ``datetime.now()`` evaluated at import time).

    Returns:
        pd.DataFrame: Frame in ``NIAM_OUTPUT_COLUMNS`` order sorted by ``SL. No``.
    """
    global queue_
    all_results = []
    
    while not queue_.empty():
        all_results.append(queue_.get())

    # Persist queued raising results before re-reading the table for export.
    if all_results:
        niam_database_updater(all_results, _date)

    output_df = _niam_output_dataframe(_date)

    # if all_results:
        
    #     for cr, node_names, access_type_dict, col_dict in all_results:
    #         # Process each result here
    #         for access_type, element in access_type_dict.items():
    #             cr_list.append(cr)
    #             node_names_list.append(node_names)
    #             niam_ticket_status_list.append(element)
    #             access_type_list.append(access_type)
    #             execution_date_list.append((lambda x: datetime.strptime(x, '%Y-%m-%d %H:%M:%S').strftime("%d-%b-%Y") if len(x) > 0 else "")(col_dict.get('Execution Date', '')))
    #             circle_list.append(col_dict.get('Circle', ''))
    #             change_responsible_list.append(col_dict.get('Change Responsible', ''))
    #             request_for_list.append(col_dict.get('Request For', ''))
    #             project_name_list.append(col_dict.get('Project Name', ''))
    #             execution_location_list.append(col_dict.get('Execution Location', ''))
            
        
            
    #     output_df = pd.DataFrame(
    #         {   
    #             "S.No": range(1, len(cr_list) + 1),             # A
    #             "Execution Date": execution_date_list,          # B
    #             "CR No": cr_list,                               # C
    #             "Node Names": node_names_list,                  # D
    #             "Access Type": access_type_list,                # E
    #             "NIAM Ticket Status": niam_ticket_status_list,  # F
    #             "Circle": circle_list,                          # G
    #             "Change Responsible": change_responsible_list,  # H
    #             "Request_For": request_for_list,                # I
    #             "Project Name": project_name_list,              # J
    #             "Execution Location": execution_location_list   # K
    #         }
    #     )
    return output_df
    


# def niam_tt_raised_failure_reattempt_row_maker(
#     result_df: pd.DataFrame, 
#     required_input_from_main_input_df: pd.DataFrame,
#     selected_cr_df_from_failed_tt_raised_df: pd.DataFrame
# ) -> pd.DataFrame:
#     selected_cr_failed_tt_raised_df_node_names_column_index = selected_cr_df_from_failed_tt_raised_df.columns.get_loc('Node Names')
#     selected_cr_failed_tt_raised_df_access_type_column_index = selected_cr_df_from_failed_tt_raised_df.columns.get_loc('Access Type')
#     selected_cr_failed_tt_raised_df_request_for_column_index = selected_cr_df_from_failed_tt_raised_df.columns.get_loc('Request For')
    
#     i = 0
#     while i < selected_cr_df_from_failed_tt_raised_df.shape[0]:
                
#         access_type_of_the_selected_row = str(selected_cr_df_from_failed_tt_raised_df.iloc[
#             i, selected_cr_failed_tt_raised_df_access_type_column_index
#         ]).lower()
        
#         request_for_for_selected_row = str(selected_cr_df_from_failed_tt_raised_df.iloc[
#                 i, selected_cr_failed_tt_raised_df_request_for_column_index
#             ])
        
#         selected_input_from_input_df = required_input_from_main_input_df.loc[
#             required_input_from_main_input_df['Access Type'].astype(str).str.lower().str.contains(
#                 access_type_of_the_selected_row
#             )
#         ]
        
#         if selected_input_from_input_df.shape[0] > 0:
#             request_type_filtered_df = selected_input_from_input_df.loc[
#                 selected_input_from_input_df["Request For"].astype(str).str.strip() == request_for_for_selected_row
#             ]
            
#             if request_type_filtered_df.shape[0] > 0:
#                 # Process the filtered data
#                 required_row = request_type_filtered_df.iloc[0].to_dict()

#                 required_row["Access Type"] = access_type_of_the_selected_row.upper()
                
#                 result_df = pd.concat(
#                     [
#                         result_df,
#                         pd.DataFrame([required_row])
#                     ],
#                     ignore_index=True
#                 )
#         i += 1
    
#     return result_df
            

# def output_niam_file_maker(df: pd.DataFrame, _date: datetime, logs: List[AnyStr]=[]):
#     global queue_, workbook_path
#     global flag
#     excel_modifier_obj = None
#     try:
#         niam_ticket_output_excel = get_niam_workbook_path_for(_date)
        
#         color_dict = {
#             "F0D807": ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K"]
#         }
        
#         # output_file_check = output_file_checker()
        
#         if output_file_check:
#             output_file_reader = pd.ExcelFile(str(niam_ticket_output_excel), engine="openpyxl")
#             output_excel_df = output_file_reader.parse("RITM Data Table")
#             del output_file_reader
            
#             output_excel_df = output_excel_df.loc[
#                 ~(   
#                     output_excel_df['NIAM Ticket Status'].astype(str).str.strip().str.lower().isin(
#                         [   
#                             'failure',
#                             'failed',
#                             '',
#                             'na',
#                             'nan',
#                             'n/a',
#                             'none'
#                         ]
#                     )
#                 )
#             ]
#             required_columns = list(output_excel_df.columns)
#             # print(f'{required_columns = }')
#             if "S.No" in required_columns:
#                 required_columns.remove("S.No")
#             output_excel_df = output_excel_df[required_columns]
            
#             output_df = output_df_maker()
            
#             list_of_output_df_columns = list(output_df.columns)
#             if "S.No" in list_of_output_df_columns:
#                 list_of_output_df_columns.remove("S.No")
            
#             output_df = output_df[list_of_output_df_columns]
            
#             if output_df.shape[0] > 0 and output_excel_df.shape[0] > 0:
#                 writer = pd.ExcelWriter(niam_ticket_output_excel, engine="openpyxl", mode="w")
                
#                 output_df = pd.concat(
#                     [
#                         output_excel_df,
#                         output_df
#                     ]
#                 )
                
#                 output_df.insert(0, "S.No", range(1, len(output_df) + 1))
#                 output_df.to_excel(writer, sheet_name="RITM Data Table", index=False)
#                 writer.close()
#                 del writer
                
#                 excel_modifier_obj = ExcelModifier(
#                     str(niam_ticket_output_excel),
#                     sheet_name="RITM Data Table"
#                 )
#                 excel_modifier_obj.special_styler(color_dict, True)
#                 # del excel_modifier_obj
            
        
#         else:
#             output_df = output_df_maker()
            
#             if output_df.shape[0] > 0:
#                 writer = pd.ExcelWriter(niam_ticket_output_excel, engine="openpyxl", mode="w")
#                 output_df.to_excel(writer, sheet_name="RITM Data Table", index=False)
#                 writer.close()
#                 del writer
                
#                 excel_modifier_obj = ExcelModifier(
#                     str(niam_ticket_output_excel),
#                     sheet_name="RITM Data Table"
#                 )
#                 excel_modifier_obj.special_styler(color_dict, True)
#                 # del excel_modifier_obj
        
#         if excel_modifier_obj:
#             max_row = excel_modifier_obj.total_rows
#             column_value = excel_modifier_obj.column_index("NIAM Ticket Status")
#             for row in range(excel_modifier_obj.header_row+1, max_row+1):
#                 # cell_value = str(excel_modifier_obj.get_data(row, column_value)).strip().lower()
#                 cell_value = str(excel_modifier_obj.get_data(row, "NIAM Ticket Status")).strip().lower()
#                 # print(cell_value)
#                 if cell_value in [
#                     'failure',
#                     'failed',
#                     '',
#                     'na',
#                     'nan',
#                     'n/a',
#                     'none']:
#                     excel_modifier_obj.colorizer_based_on_cell_value(row, column_value, "FF0000")
            
#             excel_modifier_obj.save()
#             del excel_modifier_obj
    
#     except Exception as e:
#         flag = "Unsuccessful"
        
#         if manager:
#             manager.show_info_signal.emit(
#                 f"{e.__title__()}",
#                 f"{traceback.format_exc()}\n\n{e}",
#                 "error"
#             )
#         else:
#             messagebox = Messagebox()
            
#             messagebox.showerror(
#                 f"{e.__title__()}",
#                 f"{traceback.format_exc()}\n\n{e}"
#             )


def output_file_checker(_date: Optional[datetime] = None) -> bool:
    """True when this date's RITM Output workbook has already been written.

    Checks ``get_niam_output_path_for(_date or datetime.now()).exists()`` (uses
    ``active_region`` via ``get_niam_output_path_for``). Retained helper (used by
    legacy commented flows; ``run_task`` checks ``is_file()`` directly).

    Args:
        _date: Optional night date (defaults to current local datetime when None).

    Returns:
        bool: True if a filesystem entry exists at the output workbook path.
    """
    return get_niam_output_path_for(_date or datetime.now()).exists()


def niam_ticket_raise_using_thread(
    df: pd.DataFrame,
    user_name: str,
    _date: datetime,
    logs: Optional[List[AnyStr]] = None,
    headless_mode: bool = False,
    session_file: Union[str, os.PathLike, None] = None,
    runtime: Optional[dict] = None,
    task: Optional[dict] = None,
    timestamp_fn=None,
) -> List[AnyStr]:
    """Raise the NIAM tickets for ``df``, with one browser batch per thread.

    Full flow:
        1. If ``df`` is None or has zero rows, logs and returns
           ``output_niam_file_maker(_date, logs)`` immediately without any NIAM login.
        2. Updates global ``sr_or_change_index`` to the position of ``"SR OR
           CHANGE NO"`` in ``df.columns`` (left unchanged when column absent).
        3. Batches row positions with ``cbm.main_method(df.shape[0], logs)``
           (``batch_maker_based_on_len`` -> chunks of 3 indices). On failure or
           empty batches, logs and exports current DB results without raising.
        4. Resolves ``session_path`` from ``session_file`` or ``NIAM_SESSION_FILE``
           (raises ``RuntimeError`` if neither is set). Calls
           ``pcm.niam_session_maker(user_name, logs, session_file=session_path,
           runtime=runtime, task=task, timestamp_fn=timestamp_fn)`` up to 3 times,
           breaking early when logs indicate fatal credential errors
           (``"Could not load NIAM credentials"``, ``"NiamAuthenticationError"``,
           ``"NiamCredentialsError"``). Keeps the supplied ``session_path`` string
           on success (the helper's second return value is not the path).
        5. On login failure: calls ``pcm.clear_user_notice(runtime, status=None)``
           (best effort), emits ``pcm.show_user_alert`` with a NIAM login-failed
           dialog only when ``runtime["alert_required"]`` is not already set
           (best effort), and raises ``RuntimeError`` with last error detail.
        6. Submits every batch to ``ThreadPoolExecutor(max_workers=3)`` running
           ``thread_task`` and waits on ``future.result()``. Calls
           ``pcm.niam_session_breaker(session_file=session_path)`` in a
           try/except that logs cleanup failures, drains ``glogs`` into ``logs``
           and returns ``output_niam_file_maker(_date, logs)`` (which writes all
           results to the DB and exports the workbook).

    Args:
        df: Pending NIAM rows from ``pre_checks`` (or empty frame).
        user_name: Django username whose saved NIAM OLM credentials are used.
        _date: Night date for the output workbook path.
        logs: Optional log list extended in place (new list when None).
        headless_mode: Forwarded to ``thread_task`` Chromium launches.
        session_file: Optional session storage-state JSON path.
        runtime: Optional runtime dict for notice/alert handshakes.
        task: Optional task dict forwarded to NIAM login helpers.
        timestamp_fn: Optional timestamp callable (defaults to ``_timestamp``).

    Returns:
        List[AnyStr]: ``logs`` after appending export status messages.

    Raises:
        RuntimeError: When ``session_path`` is missing, when ``pcm.niam_session_maker``
            returns False on all attempts (or fatally on attempt 1), or when
            ``pcm.niam_session_maker`` itself raises an unhandled exception
            (e.g. Playwright errors from its ``with`` block).
        Exception: Unhandled exceptions from worker ``future.result()`` calls.
    """
    global glogs, sr_or_change_index

    logs = logs if logs is not None else []
    timestamp_fn = timestamp_fn or _timestamp

    if df is None or df.shape[0] == 0:
        logs.append("No NIAM rows need a ticket; nothing to raise.")
        return output_niam_file_maker(_date, logs)

    # Resolve the CR column by name; the DB-derived frame's column order differs
    # from the old hard-coded workbook layout.
    if "SR OR CHANGE NO" in df.columns:
        sr_or_change_index = df.columns.get_loc("SR OR CHANGE NO")

    batch_creation_success, batches, logs = cbm.main_method(df.shape[0], logs)
    if not batch_creation_success or not batches:
        logs.append("Could not create NIAM batches; nothing was raised.")
        return output_niam_file_maker(_date, logs)

    logs.append(f"Created {len(batches)} batches from {df.shape[0]} NIAM TT Entries")

    session_path = session_file or os.getenv("NIAM_SESSION_FILE")
    if not session_path:
        raise RuntimeError(
            "NIAM session file path is not configured. Set NIAM_SESSION_FILE or "
            "run the task from the dashboard."
        )

    # A login can legitimately fail (bad/expired credentials, MFA not approved).
    # Retry a couple of times, then fail the task instead of looping forever.
    session_created = False
    last_error = ""
    for attempt in range(3):
        if attempt:
            logs.append(
                f"Retrying NIAM login ({attempt + 1}/3) ---- {timestamp_fn()}"
            )
        attempt_start = len(logs)
        session_created, created_file, logs = pcm.niam_session_maker(
            user_name,
            logs,
            session_file=session_path,
            runtime=runtime,
            task=task,
            timestamp_fn=timestamp_fn,
        )
        if session_created:
            # storage_state(path=...) writes the file at session_path; its return
            # value is the state dict, not the filename. Always keep the path we
            # supplied so thread_task can open it with browser.new_context().
            session_path = str(session_path)
            break

        # Keep the first line of the latest exception so the final error tells
        # the user why login failed instead of only saying "Could not log in".
        fatal_login_error = False
        for entry in reversed(logs[attempt_start:]):
            text = str(entry or "").strip()
            if (
                "Could not load NIAM credentials" in text
                or "NiamAuthenticationError" in text
                or "NiamCredentialsError" in text
            ):
                fatal_login_error = True
            if "Exception Occurred" in text or "Could not load NIAM" in text:
                last_error = text.splitlines()[0].strip()
                break
        if fatal_login_error:
            # Wrong/missing credentials will not fix themselves on retry.
            break

    if not session_created:
        # Do not leave the sign-in notice iframe open after a failed login.
        try:
            pcm.clear_user_notice(runtime, status=None)
        except Exception:
            pass
        # The login helpers normally raise an alert themselves. Only add a
        # fallback when nothing was surfaced (e.g. an unexpected early return).
        if runtime is not None and not runtime.get("alert_required"):
            try:
                pcm.show_user_alert(
                    runtime,
                    task,
                    logs,
                    timestamp_fn,
                    title="NIAM login failed",
                    text=(
                        "Could not log in to NIAM. Check the NIAM OLM ID / "
                        "password saved in NIAM Credentials and try again."
                        + (f"\n\nDetails: {last_error}" if last_error else "")
                    ),
                )
            except Exception:
                pass
        detail = f" Last error: {last_error}" if last_error else ""
        raise RuntimeError(
            "Could not log in to NIAM. Check the NIAM OLM ID / password saved on "
            f"the user profile.{detail}"
        )

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [
            executor.submit(thread_task, batch, df, session_path, headless_mode)
            for batch in batches
        ]
        for future in futures:
            future.result()

    try:
        pcm.niam_session_breaker(session_file=session_path)
    except Exception:
        logs.append(
            "Could not close the NIAM session cleanly.\n"
            f"{traceback.format_exc()}"
        )

    if glogs:
        while not glogs.empty():
            logs.append(glogs.get())

    return output_niam_file_maker(_date, logs)


# def niam_ticket_raiser(df: pd.DataFrame, user_name: str, _date: datetime, logs: List[AnyStr] = [], headless_mode: bool = False) -> List[AnyStr]:
    
#     # global request_type_index
#     # global node_managed_by_index
#     # global subtype_index
#     # global uid_type_index
#     # global policy_period_index
#     # global user_type_index
#     # global request_ip_greater_than_10_index
#     # global business_justification_index
#     # global sr_cr_start_date_time_index
#     # global sr_cr_end_date_time_index
#     # global niam_access_start_date_index
#     # global niam_access_end_date_index
#     # global execution_location_index
#     global sr_or_change_index
#     # global activity_title_index
#     # global niam_node_name_index
#     # global requested_for_email_index
#     # global activity_name_index
#     # global project_name_index
#     # global request_for_index
#     # global domain_index
#     # global access_type_index
    
#     # crs = df['SR OR CHANGE NO'].astype(str).str.strip().tolist()
#     # sr_nos = df['SL. No'].astype(str).str.strip().astype(float).astype(int).astype(str).tolist()
    
#     # request_type_index = df.columns.get_loc('Request Type')
#     # node_managed_by_index = df.columns.get_loc('Node Managed By')
#     # subtype_index = df.columns.get_loc('Subtype')
#     # uid_type_index = df.columns.get_Loc('UID Type')
#     # policy_period_index = df.columns.get_loc('Policy period')
#     # user_type_index = df.columns.get_loc('User Type')
#     # request_ip_greater_than_10_index = df.columns.get_loc('Request IP>10 ?')
#     # business_justification_index = df.columns.get_loc('Business Justification')
#     # sr_cr_start_date_time_index = df.columns.get_loc('SR_CR_Start Date-Time')
#     # sr_cr_start_date_time_index = df.columns.get_loc('SR_CR_End Date-Time')
#     # niam_access_start_date_index = df.columns.get_loc('NIAM Access Start Date')
#     # niam_access_end_date_index = df.columns.get_loc('NIAM Access End Date')
#     # execution_location_index = df.columns.get_loc('Execution Location')
#     sr_or_change_index = df.columns.get_loc('SR OR CHANGE NO')
#     # activity_title_index = df.columns.get_loc('Activity Title')
#     # niam_node_name_index = df.columns.get_loc('NIAM Node Name')
#     # requested_for_email_index = df.columns.get_loc('Requested For(email)')
#     # activity_name_index = df.columns.get_loc('Activity Name')
#     # project_name_index = df.columns.get_loc('Project Name')
#     # request_for_index = df.columns.get_loc('Request For')
#     # domain_index = df.columns.get_loc('Domain')
#     # access_type_index = df.columns.get_loc('Access Type')
    
#     output_file_check = output_file_checker()
    
#     if output_file_check:
#         niam_ticket_output_excel = niam_workbook_path_for(_date)
        
#         output_file_reader = pd.ExcelFile(str(niam_ticket_output_excel), engine="openpyxl")
#         output_excel_df = output_file_reader.parse("RITM Data Table")
#         del output_file_reader
        
#         failed_raised_tt_df = output_excel_df.loc[
#             output_excel_df["NIAM Ticket Status"].astype(str).str.strip().str.lower().isin(
#                 [   
#                     'failure',
#                     'failed',
#                     '',
#                     'na',
#                     'nan',
#                     'n/a',
#                     'none'
#                 ]
#             )
#         ]
        
#         # print(f"From OutPut Excel failed_raised_tt_df.to_markdown()\n{failed_raised_tt_df[["S.No", "CR No", "Access Type"]]}")
        
#         new_cr_entry_df = df.loc[
#             ~(
#                 df['SR OR CHANGE NO'].astype(str).str.strip().str.lower().isin(
#                     np.append(
#                         output_excel_df['CR No'].astype(str).str.strip().str.lower().unique(),
#                         np.array([
#                             'nan',
#                             'na',
#                             'none',
#                             ''
#                         ])
#                     )
#                 )
#             )
#         ]
#         required_columns = list(df.columns)
#         required_columns.remove("SL. No")
#         result_df = pd.DataFrame(columns=required_columns)
        
#         if failed_raised_tt_df.shape[0] > 0:         
#             failed_filter_df_intersection_main_df = df.loc[
#                 df['SR OR CHANGE NO'].astype(str).str.strip().str.lower().isin(
#                     failed_raised_tt_df['CR No'].astype(str).str.strip().str.lower().unique().tolist()
#                 )
#             ]
#             # print(
#             #     f"failed_filter_df_intersection_main_df.to_markdown()\n{failed_filter_df_intersection_main_df[["SL. No", "SR OR CHANGE NO", "Access Type"]]}"
#             # )
            
#             # Remove SL. No column from failed_filter_df_intersection_main_df
#             required_columns = list(failed_filter_df_intersection_main_df.columns)
#             required_columns.remove("SL. No")
#             failed_filter_df_intersection_main_df = failed_filter_df_intersection_main_df[
#                 required_columns
#             ]
            
#             for cr in failed_filter_df_intersection_main_df['SR OR CHANGE NO'].astype(str).str.strip().unique():
#                 # print(f"\n{cr = }")
#                 # Add logic to handle failed CRs here
#                 selected_cr_df_from_failed_tt_raised_df = failed_raised_tt_df.loc[
#                     failed_raised_tt_df['CR No'].astype(str).str.strip() == cr
#                 ]
                
#                 # print(f"\nselected_cr_df_from_failed_tt_raised_df\n{selected_cr_df_from_failed_tt_raised_df[["S.No", "CR No", "Access Type"]]}")
                
#                 unique_access_types_in_failed_raised_tt_df = selected_cr_df_from_failed_tt_raised_df['Access Type'].astype(str).str.strip().str.lower().unique()
                
#                 required_input_from_main_input_df = df.loc[
#                         (
#                             df['SR OR CHANGE NO'].astype(str).str.strip() == cr
#                         )
#                     ]
                
#                 # print(f"\nrequired_input_from_main_input_df\n{required_input_from_main_input_df[['SR OR CHANGE NO', 'NIAM Node Name', 'Access Type']]}")
                
#                 if required_input_from_main_input_df.shape[0] > 0 and selected_cr_df_from_failed_tt_raised_df.shape[0] > 0:
#                     result_df = niam_tt_raised_failure_reattempt_row_maker(
#                         result_df,
#                         required_input_from_main_input_df,
#                         selected_cr_df_from_failed_tt_raised_df
#                     )
                
#                 # unique_access_type_in_main_input_df = required_input_from_main_input_df[
#                 #     'Access Type'
#                 # ].astype(str).str.strip().str.lower().unique()
                
#                 # print(f"\nunique_access_type_in_main_input_df\n{list(unique_access_type_in_main_input_df)}")
                
#                 # if len(unique_access_type_in_main_input_df) > 0:
#                 #     temp_var= list(unique_access_type_in_main_input_df)[0].split('and')
#                 #     print(f"\ntemp_var\n{temp_var}")
#                 #     unique_access_intersection = set(temp_var).intersection(unique_access_types_in_failed_raised_tt_df)
                    
#                 #     print(f"\nunique_access_intersection\n{unique_access_intersection}")
#                 #     if len(unique_access_intersection) > 0:
#                 #         for selected_access_type in unique_access_intersection:
#                 #             # Add logic to handle each access type here
                            
#                 #             required_row = required_input_from_main_input_df.loc[
#                 #                 required_input_from_main_input_df['SR OR CHANGE NO'].astype(str).str.strip() == cr
#                 #             ].iloc[0].to_dict()
                            
#                 #             required_row["Access Type"] = selected_access_type
                            
#                 #             result_df = pd.concat(
#                 #                 [
#                 #                     result_df,
#                 #                     pd.DataFrame([required_row])
#                 #                 ],
#                 #                 ignore_index=True
#                 #             )    
            
#         if new_cr_entry_df.shape[0] > 0:
#             required_columns = list(new_cr_entry_df.columns)
#             required_columns.remove("SL. No")
#             # print(f"{list(new_cr_entry_df.columns) = }")
#             # print(f"{required_columns = }")
#             new_cr_entry_df = new_cr_entry_df[
#                 required_columns
#             ]
            
#             result_df = pd.concat(
#                 [
#                     result_df,
#                     new_cr_entry_df
#                 ]
#             )
#         if "SL. No" in result_df.columns:
#             required_columns = list(result_df.columns)
#             required_columns.remove("SL. No")
#             result_df = result_df[required_columns]
            
#         result_df.insert(0, "SL. No", range(1, len(result_df) + 1))
        
#         result_df["Access Type"] = result_df["Access Type"].astype(str).str.strip().str.upper()
        
#         # print(f"result_df\n{result_df[["SL. No", "SR OR CHANGE NO", "Access Type"]]}")
        
#         logs = niam_ticket_raise_using_thread(result_df, user_name, logs, headless_mode)        
    
#     elif df.shape[0] > 0:
#         logs = niam_ticket_raise_using_thread(df, user_name, logs, headless_mode)

#     df = niam_ticket_generation_df_maker(_date)
#     df = df[df['NIAM Ticket Status'].astype(str).str.strip().str.lower().isin(
#         [
#             'failure',
#             'failed',
#             '',
#             'na',
#             'nan',
#             'n/a',
#             'none'
#         ]
#     )]
#       
#    output_niam_file_maker()


# def pre_checks(_date: datetime, logs: List[AnyStr]=[]) -> Tuple[bool, Union[pd.DataFrame, None]]:
#     global workbook_path, flag
    
#     niam_input_workbook_path = get_niam_workbook_path_for(_date)
#     # print(f"NIAM Input Workbook Path: {niam_input_workbook_path}")
#     # print(f"{niam_input_workbook_path.exists() = }")
#     if not niam_input_workbook_path.exists():
#         flag = "Unsuccessful"
#         logs.append(
#             "NIAM Input Excel file not found",
#         )
        
#         logs.append(
#                 "NIAM File not found",
#                 "error"
#             )
        
            
#         return False, None, logs
    
#     else:
#         excel_file = pd.ExcelFile(str(niam_input_workbook_path), engine='openpyxl')
#         if "RITM_INPUT" not in excel_file.sheet_names:
#             flag = "Unsuccessful"
            
#             excel_file.close()
#             del excel_file
            
#             logs.append(
#                     "Worksheet named 'RITM_INPUT' not found in the 'NIAM Input_PS_Core' Workbook"
#             )
                
#             if manager:
#                 manager.show_info_signal.emit(
#                     "Worksheet Not Found",
#                     "Worksheet named 'RITM_INPUT' not found in the 'NIAM Input_PS_Core' Workbook",
#                     "error"
#                 )
            
#             return False, None, logs
        
#         else:
#             niam_input_file_df = excel_file.parse("RITM_INPUT")
#             excel_file.close()
#             del excel_file
            
#             if niam_input_file_df.shape[0] > 0:                
#                 return True, niam_input_file_df
            
#             else:
#                 flag = "Unsuccessful"
                
#                 if live_feed:
#                     live_feed.emit(
#                         "Worksheet Data for 'NIAM Input_PS_Core' Workbook is empty"
#                     )
                    
#                 if manager:
#                     manager.show_info_signal.emit(
#                         "NIAM Input Data Not Missing",
#                         "Worksheet Data for 'NIAM Input_PS_Core' Workbook is empty",
#                         "error"
#                     )
                
#                 else:
#                     messagebox = Messagebox()
#                     messagebox.showerror(
#                         "NIAM Input Data Not Missing",
#                         "Worksheet Data for 'NIAM Input_PS_Core' Workbook is empty",
#                     )
                
#                 return False, None


# def niam_input_file_maker(result_df: pd.DataFrame, _date: datetime, logs: List[AnyStr]=[]):
#     niam_workbook_path = get_niam_workbook_path_for(_date)


def output_niam_file_maker(
    _date: datetime, logs: Optional[List[AnyStr]] = None
) -> List[AnyStr]:
    """Write the NIAM ticket results to this date's RITM Output workbook.

    The input template (RITM Input) is never overwritten: the output workbook
    is a separate file next to it, containing the same RITM rows plus the
    raising status and failure reason.

    Builds ``df`` with ``output_df_maker(_date)`` (which first flushes queued
    raising results into ``NIAMTicketGenerationTable``) and resolves
    ``output_path = get_niam_output_path_for(_date)`` (``active_region``).
    When ``df`` is non-empty, creates parent folders and writes sheet
    ``RITM Data Table`` (index=False) with openpyxl, then calls
    ``style_niam_output_sheet`` before saving. Styling applies a yellow
    (``FFD966``) header with bold black text, thin borders and wrapped top-aligned
    body cells, green ``00B050`` fill for literal ``"success"`` status values and
    dark red ``C00000`` fill with bold white text for ``failure``/``failed``/
    ``fail``/``unsuccessful`` (RITM number statuses get plain body styling),
    autosizes widths from up to 300 rows clamped to 10..60 and freezes ``A2``.
    When ``df`` is empty, writes nothing and leaves any pre-existing file at
    ``output_path`` untouched (callers check file existence separately).

    Args:
        _date: The (night) date for which the results are generated.
        logs: Optional log list appended in place (new list when None).

    Returns:
        List[AnyStr]: The ``logs`` list with a saved/not-saved status message.

    Raises:
        OSError: If a non-empty workbook cannot be written (e.g. locked by Excel).
    """
    logs = logs if logs is not None else []

    df = output_df_maker(_date)
    output_path = get_niam_output_path_for(_date)

    if df.shape[0] > 0:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with pd.ExcelWriter(str(output_path), engine="openpyxl") as writer:
            df.to_excel(writer, sheet_name="RITM Data Table", index=False)
            # Status fill matches "success"/failure words only, not RITM number text.
            style_niam_output_sheet(writer.sheets["RITM Data Table"], df)
        logs.append(
            f"NIAM ticket result workbook saved and ready for download: "
            f"{output_path.name}"
        )
    else:
        logs.append(
            "NIAM ticket result workbook was not saved because it has no rows."
        )

    return logs


def pre_checks(
    _date: datetime, logs: Optional[List[AnyStr]] = None
) -> Tuple[bool, Union[pd.DataFrame, None], List[AnyStr]]:
    """Load this night's NIAM rows and keep only the ones still needing a ticket.

    A row needs raising when its NIAM Ticket Status is empty or a previous
    failure. Successful rows (which carry the raised RITM number) are skipped.

    Fetches rows with ``niam_ticket_generation_df_maker(_date=_date)`` (22:00
    access window on ``_date.date()``). Returns ``(False, None, logs)`` if it
    does not return a DataFrame or (when non-empty) lacks ``"NIAM Ticket Status"``.
    Returns ``(True, result_df, logs)`` immediately when the DataFrame is empty.
    Otherwise lowercases/strips ``NIAM Ticket Status`` (pandas ``"string"``
    dtype, so NA becomes ``pd.NA``) and keeps rows where status is NA or in
    ``["failure", "failed", "", "na", "nan", "n/a", "none"]``, reset-indexed.

    Args:
        _date: Night date for the 22:00 NIAM access window query.
        logs: Optional log list appended in place.

    Returns:
        Tuple[bool, Union[pd.DataFrame, None], list]: ``(ok, pending_df_or_None,
            logs)``. ``ok=True`` with an empty DataFrame means "nothing to raise"
            (valid state, caller exports current statuses instead).
    """
    logs = logs if logs is not None else []

    result_df = niam_ticket_generation_df_maker(_date=_date)

    if not isinstance(result_df, pd.DataFrame):
        logs.append("NIAM Ticket Generation: no dataframe returned from the database.")
        return False, None, logs

    logs.append(f"NIAM Ticket Generation DataFrame Shape: {result_df.shape}")
    if result_df.empty:
        return True, result_df, logs

    if "NIAM Ticket Status" not in result_df.columns:
        logs.append(
            "NIAM Ticket Generation: the rows have no 'NIAM Ticket Status' column."
        )
        return False, None, logs

    status = (
        result_df["NIAM Ticket Status"]
        .astype("string")
        .str.strip()
        .str.lower()
    )
    # Raised rows carry an RITM number (or Success) and are skipped on reruns.
    needs_ticket = status.isna() | status.isin(
        ["failure", "failed", "", "na", "nan", "n/a", "none"]
    )
    pending_df = result_df[needs_ticket].reset_index(drop=True)
    logs.append(
        f"NIAM Ticket Generation: {pending_df.shape[0]} of "
        f"{result_df.shape[0]} row(s) still need a ticket."
    )
    return True, pending_df, logs




def _parse_selected_date(value) -> datetime:
    """Accept the dashboard's YYYY-MM-DD string, a date or a datetime.

    Returns ``datetime.now()`` when ``value`` is None or ``""``, returns
    ``datetime`` instances unchanged, and otherwise parses ``str(value)`` with
    ``dateutil.parser.parse`` (``date`` objects stringify to ``YYYY-MM-DD`` and
    parse cleanly to midnight datetimes).

    Args:
        value: None, string, ``datetime.date`` or ``datetime.datetime``.

    Returns:
        datetime: Parsed date/datetime.

    Raises:
        ValueError: Raised ``from exc`` with message ``"Invalid date format: ..."``
            when ``dp.parse`` raises ``TypeError`` or ``ValueError``.
    """
    if value is None or value == "":
        return datetime.now()
    if isinstance(value, datetime):
        return value
    try:
        return dp.parse(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid date format: {value}") from exc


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
    """Raise the NIAM tickets for the selected night (task 9).

    ``selected_date`` is the page's night date: the NIAM access window starts at
    22:00 that night and the CRs execute the following day. The task updates
    NIAMTicketGenerationTable with each row's RITM number / failure reason and
    writes ``RITM Output_PS_Core_<night>.xlsx`` for download.

    Full flow:
        1. Uses ``GLOBAL_LOGS`` when not None (else a new list), defaults
           ``timestamp_fn`` to ``_timestamp``, sets ``runtime["status"] =
           "Running"`` and ``download_ready = False``, resets password/OTP values
           (keeping ``make_runtime`` events), and initialises
           ``notice_required``/``notice_text`` (Microsoft Authenticator sign-in
           code notice) and ``alert_required``/``alert_title``/``alert_text``/
           ``alert_seq`` (blocking error dialogs). Replaces ``queue_`` and
           ``glogs`` with fresh ``Queue()`` objects and resets
           ``sr_or_change_index = 0``.
        2. Resolves ``night = _parse_selected_date(selected_date)``, sets
           ``active_region = primary_region(regions)`` and records
           ``runtime["niam_output_path"]`` for ``active_region``.
        3. Creates ``Path(settings.MEDIA_ROOT) / "niam_sessions"`` and builds a
           per-run session file ``niam_session_<run_key>.json`` (``run_key`` from
           ``runtime.get("run_key")`` or ``%Y%m%d%H%M%S`` timestamp) and assigns
           it to ``os.environ["NIAM_SESSION_FILE"]`` so concurrent users get
           separate cookie jars.
        4. When ``task.get("id") != GENERATE_NIAM_TICKET_TASK_ID`` (9), returns
           ``Completed`` / ``download_ready=False`` early ("Nothing to do for this
           task id.") after writing ``NIAM_SESSION_FILE`` env var and creating
           ``niam_sessions`` dir, but before any login or DB row updates.
        5. Determines ``niam_user`` from ``request.user.username`` (or
           ``user_name``), logs the night and execution day (``night + 1 day``)
           and calls ``pre_checks(night, logs)``. When ``success`` and rows
           remain, runs ``niam_ticket_raise_using_thread``; otherwise calls
           ``output_niam_file_maker(night, logs)`` to export existing statuses.
        6. Checks ``get_niam_output_path_for(night).is_file()`` (uses
           ``active_region``) for ``download_ready`` and appends a log line.

    Playwright / ITSM / NIAM usage:
        NIAM ServiceNow (``airtel.service-now.com``) via Playwright Chromium only;
        ITSM is never contacted. ``pcm.niam_session_maker`` loads the user's stored
        NIAM OLM ID/password (queried before entering Playwright's sync event loop
        to avoid ``SynchronousOnlyOperation``), performs login including
        Authenticator sign-in via ``runtime`` fields and writes ``session_file``
        storage state. Up to 3 worker threads open ``pcm.niam_new_page_opener``
        pages from that storage state and call ``pcm.niam_tt_raiser`` per row (which
        submits NIAM forms on ServiceNow and reads the newest RITM number from the
        requests list). ``pcm.niam_session_breaker`` logs out / cleans up the
        session file.

    File writes:
        ``MEDIA_ROOT/niam_sessions/`` directory and per-run session storage JSON
        (deleted by ``niam_session_breaker`` when cleanup succeeds) plus
        ``RITM Output_PS_Core_<dd_Mon_yyyy>.xlsx`` (sheet ``RITM Data Table``) in
        ``<HOST_DOWNLOAD_FOLDER>/<dd_Mon_yyyy>/NIAM_Excel_files/<active_region>/``
        whenever the output DataFrame is non-empty. RITM Input template is never
        written. After ``run_task`` returns, ``views._runner`` copies
        ``download_name`` into every selected region folder (task 9 is in
        ``REGION_FANOUT_TASK_IDS``) and rewrites ``runtime["download_name"]``.

    Runtime status values:
        Sets ``runtime["status"]`` to ``"Running"`` and never sets a terminal value
        directly. ``views.start_task``'s ``_runner`` sets ``runtime["status"]`` to
        ``result["status"]`` (``"Completed"``) on a normal return or ``"Failed"``
        when an exception escapes (this function has no outer try/except).
        Individual row raising failures are stored in the DB and output workbook
        and still yield task-level ``status="Completed"``.

    Args:
        request: Django request (``request.user.username`` supplies NIAM username).
        task: Task dict (None treated as ``{}``; ``id`` must be 9 to raise tickets).
        runtime: Mutable per-run runtime dict (new dict used when None).
        GLOBAL_LOGS: Log list reused in place when not None.
        timestamp_fn: Optional timestamp callable (defaults to ``_timestamp``).
        selected_date: Night date (``YYYY-MM-DD`` string, ``date``/``datetime``,
            or None/empty for current local datetime).
        user_email: Unused (accepted for runner signature compatibility).
        user_name: Fallback username when ``request.user.username`` is absent.
        regions: Selected regions (primary/first sets ``active_region`` output dir).

    Returns:
        dict: Normal path ``{"status": "Completed", "download_ready": bool,
            "download_name": str(output_path) if download_ready else "",
            "message": message}`` (``message`` mentions raised row count or that
            no rows needed a ticket). Non-task-9 id returns
            ``{"status": "Completed", "download_ready": False, "message":
            "Nothing to do for this task id."}``.

    Raises:
        ValueError: If ``selected_date`` is a non-empty string that ``dateutil``
            cannot parse.
        RuntimeError: If NIAM session file path is unconfigured or NIAM login
            fails (propagated from ``niam_ticket_raise_using_thread``).
        Exception: Database, workbook write or worker future errors propagate.
    """
    global glogs, sr_or_change_index, queue_, active_region

    logs = GLOBAL_LOGS if GLOBAL_LOGS is not None else []
    # Respect the dashboard's timestamp helper when one is supplied.
    timestamp_fn = timestamp_fn or _timestamp
    task = task or {}
    runtime = runtime if runtime is not None else {}

    runtime["status"] = "Running"
    runtime["download_ready"] = False

    # Events are created by make_runtime() and must stay stable for the run.
    runtime["password_required"] = False
    runtime["password"] = None
    runtime["otp_required"] = False
    runtime["otp"] = None

    # Read-only notice shown during the Microsoft Authenticator sign-in.
    runtime["notice_required"] = False
    runtime["notice_text"] = ""

    # Blocking alert dialog (missing/wrong NIAM credentials).
    runtime["alert_required"] = False
    runtime["alert_title"] = ""
    runtime["alert_text"] = ""
    runtime["alert_seq"] = 0

    queue_ = Queue()
    glogs = Queue()
    sr_or_change_index = 0

    # This module is loaded fresh for every run. The workbook is region-based;
    # the per-user isolation remains in the browser session file and TaskRun
    # ownership.
    night = _parse_selected_date(selected_date)
    active_region = primary_region(regions)
    runtime["niam_output_path"] = str(
        get_niam_output_path_for(night, region=active_region)
    )

    # Each run gets its own NIAM browser session storage file so concurrent
    # users never overwrite each other's cookies.
    session_dir = Path(settings.MEDIA_ROOT) / "niam_sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    run_key = runtime.get("run_key") or datetime.now().strftime("%Y%m%d%H%M%S")
    session_file = session_dir / f"niam_session_{run_key}.json"
    os.environ["NIAM_SESSION_FILE"] = str(session_file)

    if task.get("id") != GENERATE_NIAM_TICKET_TASK_ID:
        return {
            "status": "Completed",
            "download_ready": False,
            "message": "Nothing to do for this task id.",
        }

    # NIAM credentials are stored against the Django username.
    niam_user = getattr(getattr(request, "user", None), "username", None) or user_name
    execution_day = night + timedelta(days=1)
    logs.append(
        f"Raising NIAM tickets for the night of {night:%d-%m-%Y} "
        f"(CRs execute {execution_day:%d-%m-%Y})."
    )

    success, result_df, logs = pre_checks(night, logs)

    if success and result_df is not None and result_df.shape[0] > 0:
        logs = niam_ticket_raise_using_thread(
            result_df,
            niam_user,
            night,
            logs,
            False,
            session_file=str(session_file),
            runtime=runtime,
            task=task,
            timestamp_fn=timestamp_fn,
        )
        message = (
            f"NIAM ticket raising finished for {result_df.shape[0]} row(s). "
            "Download the RITM Output workbook."
        )
    else:
        logs.append("No NIAM rows need a ticket; exporting the current statuses.")
        logs = output_niam_file_maker(night, logs)
        message = "No NIAM rows needed a ticket; the current statuses were exported."

    output_path = get_niam_output_path_for(night)
    download_ready = output_path.is_file()

    if download_ready:
        logs.append(f"Output workbook ready: {output_path}")
    else:
        logs.append("No output workbook was produced for this run.")

    return {
        "status": "Completed",
        "download_ready": download_ready,
        "download_name": str(output_path) if download_ready else "",
        "message": message,
    }
