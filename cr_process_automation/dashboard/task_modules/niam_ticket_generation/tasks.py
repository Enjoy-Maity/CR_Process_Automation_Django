"""NIAM input template generation and Fetch CRs automation (tasks 7 and 8).

Serves two NIAM Template Database flows selected by ``task["id"]`` in
``run_task`` (plus a strict-generation fallback for unexpected ids). This
module performs database and Excel workbook work only: despite importing
``sync_playwright``, it launches no browser and does not log in to ITSM or NIAM
(actual NIAM ticket submission runs in task 9,
``niam_ticket_generation.niam_ticket_generation_tasks``).

* Task 7, ``NIAM Ticket Generation`` (``NIAM_GENERATE_TASK_ID``): strict NIAM
  input template generation for CRs that are Planned, have ``NIAM Ticket
  Required (Yes/No) = Yes`` and a non-blank ``NIAM Node Type`` (and non-empty
  node details from ``Node Details`` for row creation), reusing existing
  ``NIAMTicketGenerationTable`` rows when present.
* Task 8, ``Fetch CRs`` (``FETCH_CRS_TASK_ID``): validates the selected night
  date, rebuilds ``SelectedDateTable`` for execution date ``night + 1 day``
  from active ``MasterCRDatabase`` rows, then adds NIAM template rows for CRs
  marked ``NIAM Ticket Required = Yes`` while keeping existing NIAM rows.
* Any other task id: logs the unexpected id and runs strict generation
  (``include_all_crs=False``) without copying the workbook to other region
  folders.

Inputs:
    ``selected_date`` (night date ``YYYY-MM-DD``; CRs execute ``night + 1 day``),
    ``regions`` (first/primary region sets module-global ``active_region`` and
    determines ``runtime["niam_template_path"]``; known region keys in
    ``selected_region_names(regions)`` receive published workbook copies),
    active ``MasterCRDatabase`` and ``SelectedDateTable`` rows,
    ``CRWiseStatus`` (optional ``NIAM_Ticket`` column exclusion when present),
    ``NIAMTicketGenerationTable`` (existing rows and manual edits are
    authoritative and reused), and reference tables used by
    ``mail_id_worksheet_df_maker`` (``UserManagement``, ``NIAMCircleTable``
    and the five dropdown source tables: ``NIAMProjectNameTable``,
    ``NIAMActivityNameTable``, ``NIAMAccessTypeTable``, ``NIAMRequestForTable``,
    ``NiamDomainsTable``).

Outputs (files written):
    ``RITM Input_PS_Core_<dd_Mon_yyyy>.xlsx`` at
    ``niam_template_path_for(night, region=active_region)`` under
    ``HOST_DOWNLOAD_FOLDER/<dd_Mon_yyyy>/NIAM_Excel_files/<region>/``.
    Contains visible sheet ``RITM_INPUT`` (list ``DataValidation`` dropdowns,
    styled headers/body) and hidden sheet ``Mail_ID_Worksheet``. For task 7 and
    task 8 (and when reused from existing rows), ``_publish_niam_workbook``
    copies the same full-night workbook into each selected region's folder so
    per-row Save by region finds a workbook there.

Side effects:
    Uses the ``default`` (master) database (replica used only for
    ``cr_wise_status_df_maker`` and ``mail_id_worksheet_df_maker`` reads via
    their default managers): upserts ``NIAMTicketGenerationTable`` rows via
    ``niam_data_updater`` (which also verifies replication), prunes unraised
    rows no longer marked required and renumbers ``SL. No`` compactly after
    deletions, and (task 8) rebuilds ``SelectedDateTable`` rows. Acquires
    blocking ``file_lock`` locks around workbook writes (timeout caught where
    handled by callers). Mutates ``runtime`` (``status="Running"``,
    ``download_ready=False``, password/OTP flags reset, ``total_crs``,
    ``niam_template_path``) and appends messages to ``GLOBAL_LOGS``. Returned
    dict ``status`` values are ``"Completed"`` or ``"Failed"`` (initial workbook
    lock timeout); task 8 date/data validation raises ``ValidationException``
    or ``NotFoundException`` which propagate to the task runner.
"""

import os
import queue
import re
import shutil
import time
import traceback
import subprocess
import pandas as pd
import numpy as np
from pathlib import Path
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from playwright.sync_api import sync_playwright
from typing import AnyStr, List, Union, Tuple
from queue import Queue
import dateutil.parser as dp
from openpyxl import load_workbook
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.utils import column_index_from_string, get_column_letter
from dashboard.views import _timestamp
from dashboard.exceptions import NotFoundException, ValidationException
from dashboard.models import (
    SelectedDateTable,
    MasterCRDatabase,
    NIAMTicketGenerationTable,
)
from django.conf import settings
from django.http import JsonResponse
from django.db import transaction
from dashboard.utils.file_locks import file_lock
from dashboard.utils.niam_paths import niam_template_path_for
from dashboard.utils.region_paths import DEFAULT_REGION, primary_region, selected_region_names
from dashboard.task_modules.dependencies.excel_modifier import ExcelModifier
from dashboard.task_modules.dependencies.extra_dependencies import (
    selected_date_df_maker, 
    cr_wise_status_df_maker,
    _norm_series,
    niam_circle_df_maker,
    mail_id_worksheet_df_maker,
    niam_data_updater,
    renumber_niam_sno,
    NIAM_DROPDOWN_SOURCES,
    NIAM_FIELD_TO_COLUMN,
    NIAM_COLUMN_TO_FIELD_MAPPING,
    NIAM_DATETIME_FIELDS,
)


# Set by run_task; this module is loaded fresh for every run.
active_region = DEFAULT_REGION


def niam_workbook_path_for(date_: datetime, region=None) -> Path:
    """RITM Input workbook path for one night and region.

    Delegates to ``niam_template_path_for``. Uses ``active_region`` (module
    global set by ``run_task``, initially ``DEFAULT_REGION`` = ``"all"``) when
    ``region`` is None or empty.

    Args:
        date_: Night date used to build the ``%d_%b_%Y`` label.
        region: Optional region name/key overriding ``active_region``.

    Returns:
        Path: Full RITM Input workbook path (not created by this function).
    """
    return niam_template_path_for(date_, region=region or active_region)


def get_max_row_in_column(worksheet, column_index: int) -> int:
    """Return the last row holding a value in the given 1-based column.

    Scans rows ``1..worksheet.max_row`` for values other than None or ``""``.
    Returns ``1`` when the column has no non-empty cells.

    Args:
        worksheet: openpyxl worksheet to inspect.
        column_index: 1-based column index.

    Returns:
        int: 1-based index of the last non-empty row (minimum 1).
    """
    last_row = 1
    for row in range(1, worksheet.max_row + 1):
        if worksheet.cell(row=row, column=column_index).value not in (None, ""):
            last_row = row
    return last_row


def _cell_text(value) -> str:
    """Return a cell value as text, mapping None/NaN/NaT to an empty string.

    Maps scalar ``pd.isna(value)`` True to ``""`` (ignoring TypeError/ValueError
    from non-scalar ``isna`` checks) and also maps strings equal to ``"nan"``,
    ``"nat"`` or ``"none"`` (case-insensitive after stripping) to ``""``. Other
    values return ``str(value)`` verbatim (without stripping surrounding spaces).

    Args:
        value: Cell value from a DataFrame or worksheet.

    Returns:
        str: Cleaned string value, or ``""`` for missing/placeholder values.
    """
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value)
    return "" if text.strip().lower() in ("nan", "nat", "none") else text


def node_names_checker(node_type_var_list, node_names):
    """Decide which NIAM node rows to create for a single CR.

    The helper used by the legacy automation script was never committed to this
    repository, so this is a faithful-contract stand-in: it returns
    ``(ok, node_names)`` where ``node_names`` is the list of individual node
    names to raise a NIAM row for, applying the safest defensible behaviour:

      * a CR is only eligible when a NIAM Node Type is present, and
      * every non-empty entry of "Node Details" becomes one node row,
        de-duplicated while preserving order.

    Swap in the canonical implementation if/when it becomes available.

    Args:
        node_type_var_list: Candidate ``NIAM Node Type`` values (comma-split list).
        node_names: Candidate node names parsed from ``Node Details``.

    Returns:
        Tuple[bool, list]: ``(False, [])`` when no non-blank/non-nan type or no
        non-blank/non-nan node name remains; otherwise ``(True, cleaned_names)``.
    """
    types = [
        str(t).strip()
        for t in (node_type_var_list or [])
        if str(t).strip() and str(t).strip().lower() not in ("nan", "none")
    ]
    if not types:
        return False, []

    cleaned = []
    for name in node_names or []:
        text = str(name).strip()
        if not text or text.lower() in ("nan", "none"):
            continue
        if text not in cleaned:
            cleaned.append(text)

    if not cleaned:
        return False, []
    return True, cleaned


def niam_workbook_template_maker(df: pd.DataFrame, mail_id_worksheet_df: pd.DataFrame, date_: datetime):
    """Write and style the RITM Input workbook with dropdown data validation.

    Creates parent folders, unlinks any existing file at
    ``niam_workbook_path_for(date_)`` (using ``active_region``), writes ``df`` to
    sheet ``RITM_INPUT`` and ``mail_id_worksheet_df`` to ``Mail_ID_Worksheet``
    (index=False), then hides ``Mail_ID_Worksheet``. For every field in
    ``NIAM_DROPDOWN_SOURCES`` whose mapped column name exists in both DataFrames,
    builds an openpyxl list ``DataValidation`` formula pointing at
    ``'Mail_ID_Worksheet'!$<col>$2:$<col>$<last>`` (where ``<last>`` is the last
    non-empty cell in that source column, skipping the field when ``<last> < 2``)
    and applies it to ``<target_col>2:<target_col><input_max_row>`` with
    ``allow_blank=True`` and an "Invalid Option" error alert. Saves via openpyxl,
    then runs ``ExcelModifier(..., wrap_text=True).special_styler`` with peach
    ``F4B084`` fills on header cells A-S and Y and green ``92D050`` on T-X plus body
    borders/wrapping/alignment, width adjustment and save.

    Args:
        df: RITM input rows and header names for ``RITM_INPUT``.
        mail_id_worksheet_df: Lookup/dropdown lists for hidden ``Mail_ID_Worksheet``.
        date_: Night date selecting the workbook location.

    Returns:
        str: Path string of the saved workbook.

    Raises:
        OSError: If an existing file is locked or the directory is not writable.
        Exception: Propagates openpyxl/pandas/ExcelModifier write errors.
    """
    niam_workbook_path = niam_workbook_path_for(date_)

    niam_workbook_path.parent.mkdir(parents=True, exist_ok=True)
    
    niam_workbook_path.unlink(missing_ok=True)
    
    mail_id_sheetname = "Mail_ID_Worksheet"
    
    # print(df)
    
    writer = pd.ExcelWriter(niam_workbook_path, engine='openpyxl')
    df.to_excel(writer, sheet_name="RITM_INPUT", index=False)
    mail_id_worksheet_df.to_excel(writer, sheet_name=mail_id_sheetname, index=False)
    writer.close()
    del writer
    
    wkbk = load_workbook(str(niam_workbook_path))
    input_worksheet = wkbk["RITM_INPUT"]
    mail_id_worksheet = wkbk[mail_id_sheetname]
    mail_id_worksheet.sheet_state = "hidden"
    
    project_name_range = None  # placeholder replaced below by dynamic ranges

    # The five dropdown lists live in the hidden Mail_ID_Worksheet sheet. Build
    # each validation range from the actual position of its list column in the
    # sheet (and target the matching RITM_INPUT column), so the layout of the
    # generated sheet is free to change without silently breaking the dropdowns.
    max_row = input_worksheet.max_row
    input_columns = list(df.columns)
    list_columns = list(mail_id_worksheet_df.columns)

    for field in NIAM_DROPDOWN_SOURCES:
        col_name = NIAM_FIELD_TO_COLUMN[field]
        if col_name not in input_columns or col_name not in list_columns:
            continue

        target_letter = get_column_letter(input_columns.index(col_name) + 1)
        source_letter = get_column_letter(list_columns.index(col_name) + 1)
        source_last_row = get_max_row_in_column(
            mail_id_worksheet, column_index_from_string(source_letter)
        )
        if source_last_row < 2:
            continue

        dv = DataValidation(
            type="list",
            formula1=(
                f"'{mail_id_sheetname}'!"
                f"${source_letter}$2:${source_letter}${source_last_row}"
            ),
            allow_blank=True,
            error="Select from list only",
            errorTitle="Invalid Option",
        )
        input_worksheet.add_data_validation(dv)
        dv.add(f"{target_letter}2:{target_letter}{max_row}")

    wkbk.save(str(niam_workbook_path))
    wkbk.close()
    del wkbk
    
    excel_modifier_obj = ExcelModifier(
        str(niam_workbook_path),
        "RITM_INPUT",
        wrap_text=True
    )
    
    # Excel styling: peach header fill on A-S and Y, green on T-X; special_styler saves.
    column_index_color_dict = {
        "F4B084": ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N", "O", "P", "Q", "R", "S", "Y"],
        "92D050": ["T", "U", "V", "W", "X"]
    }
    excel_modifier_obj.special_styler(column_index_color_dict)
    del excel_modifier_obj

    return str(niam_workbook_path)
 


def niam_input_initiator(
    filtered_df: pd.DataFrame, 
    mail_id_worksheet_df: pd.DataFrame, 
    niam_circle_df: pd.DataFrame, 
    date_: datetime,
    include_all_crs: bool = False):
    """Build the RITM input frame (one row per CR, full node list) from ``filtered_df``.

    ``include_all_crs`` keeps CRs whose NIAM fields are still blank so the user
    can fill the row in on the NIAM Template Database page. Strict ticket
    generation leaves it False so only fully-specified CRs produce rows.

    Processes each unique ``CR No`` (using the first matching row's fields):
    ``NIAM Node Type`` is split on commas and ``Node Details`` has commas removed
    and is split on newlines into non-blank node names; both feed
    ``node_names_checker``. When that check fails and ``include_all_crs=True``, a
    placeholder ``[""]`` node list allows the CR through. Rows are only appended
    inside ``try`` blocks that swallow per-CR exceptions and skip to the next CR.
    Unlike the legacy per-node/per-access-type expansion, one output row is
    appended per eligible CR and ``NIAM Nodes`` stores the original
    ``node_details_value`` text.

    Defaulted values and windows (anchored to ``date_``, the night date):
    ``Request Type="NIAM"``, ``Node Managed By="Ericsson"``, ``Subtype="Bharti
    Airtel"``, ``UID Type="OLMID"``, ``Policy period="TEMPORARY"``, ``Request
    IP>10 ?="No"``, ``Execution Location="Partner Office"``; ``Request For``,
    ``Domain``, ``Access Type``, ``Activity Name``, ``Project Name`` start blank.
    ``SR_CR_Start`` is next-day 00:00:00 and ``SR_CR_End`` next-day 06:00:00;
    ``NIAM Access Start`` is ``date_`` 22:00:00 and ``NIAM Access END`` next-day
    08:00:00. ``Requested For(email)`` maps ``Activity Executor`` via ``Mail ID``;
    ``User Type`` maps ``Circle`` -> ``NIAM Circles`` -> ``NIAM Circle Name``
    (both lookups from ``mail_id_worksheet_df``). ``Business Justification``
    embeds the mapped NIAM circle name and the 10PM-08AM access note.

    Produces a 23-column DataFrame (columns A-W, no ``NIAM Ticket Status``
    column), upserts it into ``NIAMTicketGenerationTable`` via
    ``niam_data_updater`` for ``execution_date = date_ + 1 day`` (upsert key
    ``execution_date, sr_or_change_number, access_type``; ``SL. No`` managed by
    ``renumber_niam_sno`` inside that helper) and writes the workbook with
    ``niam_workbook_template_maker``.

    Args:
        filtered_df: Pre-filtered CR rows with planning and NIAM columns.
        mail_id_worksheet_df: Mail ID, circle mapping and dropdown list frame.
        niam_circle_df: Accepted for caller compatibility; not used in this body
            (circle mappings come from ``mail_id_worksheet_df``).
        date_: Night date for schedule windows, execution date and workbook path.
        include_all_crs: Keep CRs lacking valid node details as placeholders.

    Returns:
        Path or None: ``niam_workbook_path_for(date_)`` (``Path`` object) when
        ``filtered_df`` is non-empty; implicit ``None`` when ``filtered_df`` is empty.

    Raises:
        KeyError: If required columns (e.g. ``Activity Executor``, ``NIAM Node
            Type``) are missing from a non-empty ``filtered_df``.
        Exception: Database upsert or workbook write failures propagate.
    """
    
    if filtered_df.shape[0] > 0:
        unique_crs = filtered_df["CR No"].astype(str).str.strip().unique()
        
        change_responsible_mail_ids = dict(
            zip(
                mail_id_worksheet_df["Change Responsible"], 
                mail_id_worksheet_df["Mail ID"]
            )
        )
        
        cr_niam_circle_to_niam_circle_name_mapping = dict(
            zip(
                mail_id_worksheet_df["NIAM Circles"].astype(str).str.strip(),
                mail_id_worksheet_df["NIAM Circle Name"].astype(str).str.strip()
            )
        )
        
        cr_circle_to_niam_circle_mapping = dict(
            zip(
                mail_id_worksheet_df["Circle"].astype(str).str.strip(),
                mail_id_worksheet_df["NIAM Circles"].astype(str).str.strip()
            )
        )
        
        # from pprint import pprint
        # print("cr_niam_circle_to_niam_circle_name_mapping =")
        # pprint(cr_niam_circle_to_niam_circle_name_mapping)
        # print("\ncr_circle_to_niam_circle_mapping =")
        # pprint(cr_circle_to_niam_circle_mapping)
        
        niam_input_template_df = pd.DataFrame()
        
        requested_for_email = []
        request_type = []
        request_for = []
        node_managed_by = []
        subtype = []
        domain = []
        access_type = []
        uid_type = []
        policy_period = []
        user_type = []
        request_ip = []
        sr_or_change_number = []
        activity_title = []
        sr_cr_start_date_time = []
        sr_cr_end_date_time = []
        niam_access_start_date = []
        niam_access_end_date = []
        business_justification = []
        node_details = []
        activity_name = []
        project_name = []
        execution_location = []
        
        
        activity_executor_index = filtered_df.columns.get_loc("Activity Executor")
        circle_index = filtered_df.columns.get_loc("Circle")
        activity_type_index = filtered_df.columns.get_loc("Activity Type")
        niam_node_type_index = filtered_df.columns.get_loc("NIAM Node Type")
        node_details_index = filtered_df.columns.get_loc("Node Details")
        
        # today_date = datetime.now()
        # today_date = today_date.replace(hour=0, minute=0, second=0, microsecond=0)
        today_date = date_.replace(hour=0, minute=0, second=0, microsecond=0)

        # today_date = today_date.strftime('%d-%m-%Y %H:%M:%S')

        # tomorrow_date = datetime.now() + timedelta(days=1)
        tomorrow_date = date_ + timedelta(days=1)
        tomorrow_date = tomorrow_date.replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        cr_start_date_time = tomorrow_date
        cr_start_date_time = cr_start_date_time.strftime("%Y-%m-%d %H:%M:%S")

        cr_end_date_time = tomorrow_date + timedelta(hours=6)
        cr_end_date_time = cr_end_date_time.strftime("%Y-%m-%d %H:%M:%S")

        # NIAM access window is 22:00 on the night date to 08:00 the next morning.
        niam_access_start_date_var = today_date.replace(hour=22)
        niam_access_start_date_var = niam_access_start_date_var.strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        niam_access_end_date_var = tomorrow_date + timedelta(hours=8)
        niam_access_end_date_var = niam_access_end_date_var.strftime("%Y-%m-%d %H:%M:%S")

        business_justification_var = "Access required for CR execution ({} circle).\nRemark :- Please provide access from 10PM to 08AM as requested to ensure pre-post backup and for rollback scenario in worst case."
        
        i = 0
        while i < unique_crs.size:
            # print(f"{i =}")
            cr = unique_crs[i]
            selected_cr_df = filtered_df.loc[filtered_df["CR No"] == cr]
            
            node_type_var = _cell_text(selected_cr_df.iloc[0, niam_node_type_index])
            
            node_type_var_list = [element.strip() for element in node_type_var.split(",")]
            node_details_value = _cell_text(
                selected_cr_df.iloc[0, node_details_index]
            )
            # Remove commas so nodes are separated by newlines only.
            node_names = re.sub(r",", "", node_details_value)
            node_names = [str(element).strip() for element in re.split("\n", node_names) if len(str(element).strip())> 0]
            # print(f"{cr = }\n{node_type_var = }\n{node_type_var_list = }\n{node_names = }\n")
            
            bool_result, node_names_list = node_names_checker(node_type_var_list, node_names)
            # print(f"\n{bool_result = }\n{node_names_list = }")
            
            if not bool_result and include_all_crs:
                # Keep the CR in the template even though its NIAM fields are
                # still blank; the blank node name marks it as a placeholder.
                node_names_list = [""]
                bool_result = True
            
            if bool_result:
                try:
                    # One row per CR: "NIAM Nodes" holds the full node list,
                    # so there is no per-node row expansion any more.
                    if node_names_list or include_all_crs:
                        # Entry for NIAM Nodes
                        node_details.append(
                            node_details_value
                        )
                        
                        # Entry for Request for (email)
                        requested_for_email.append(
                            change_responsible_mail_ids.get(
                                str(selected_cr_df.iloc[0, activity_executor_index]), 
                                ""
                            )
                        )
                        
                        # Entry for Request Type Column
                        request_type.append(
                            "NIAM"
                        )
                        
                        # Entry for Request For Column
                        request_for.append(
                            ""
                        )
                        
                        # Entry for Node Managed By Column
                        node_managed_by.append(
                            "Ericsson"
                        )
                        
                        # Entry for Subtype Column
                        subtype.append(
                            "Bharti Airtel"
                        )
                        
                        # Entry for Domain Column
                        domain.append(
                            ""
                        )
                        
                        # Entry for Access Type Column
                        access_type.append(
                            ""
                        )
                        
                        # Entry for UID Type
                        uid_type.append(
                            "OLMID"
                        )
                        
                        # Entry for Policy Period
                        policy_period.append(
                            "TEMPORARY"
                        ) 
                        
                        # Entry for User Type Column
                        user_type.append(
                            cr_niam_circle_to_niam_circle_name_mapping.get(
                                        cr_circle_to_niam_circle_mapping.get(
                                            str(selected_cr_df.iloc[0, circle_index]), 
                                            ""
                                        ), 
                                    "")
                        )
                        
                        # Entry for Request IP column
                        request_ip.append(
                            "No"
                        )
                        
                        # Entry for SR or Change No Column
                        sr_or_change_number.append(
                            cr
                        )
                        
                        # Entry for Activity Title Column
                        activity_title.append(
                            selected_cr_df.iloc[0, activity_type_index]
                        )
                        
                        # Entry for SR CR Start Date Time Column
                        sr_cr_start_date_time.append(
                            cr_start_date_time
                        )
                        
                        # Entry for SR CR End Date Time Column
                        sr_cr_end_date_time.append(
                            cr_end_date_time
                        )
                        
                        # Entry for NIAM Access Start Date Column
                        niam_access_start_date.append(
                            niam_access_start_date_var
                        )
                        
                        # Entry for NIAM Access End Date Column
                        niam_access_end_date.append(
                            niam_access_end_date_var
                        )
                        
                        # Entry for Business Justification Column
                        # print(f"{str(selected_cr_df.iloc[0, circle_index]) = }")
                        # print(f"{cr_niam_circle_to_niam_circle_name_mapping.get(
                        #                 cr_circle_to_niam_circle_mapping.get(
                        #                     str(selected_cr_df.iloc[0, circle_index]), 
                        #                     ""
                        #                 ), 
                        #             "") =}")
                        business_justification.append(
                            business_justification_var.format(
                                    cr_niam_circle_to_niam_circle_name_mapping.get(
                                        cr_circle_to_niam_circle_mapping.get(
                                            str(selected_cr_df.iloc[0, circle_index]), 
                                            ""
                                        ), 
                                    "")
                            )
                        )
                        
                    
                        
                        # Entry for Activity Name Column
                        activity_name.append("")
                        
                        # Entry for Project Name Column
                        project_name.append("")
                        
                        # Entry for Execution Location Column
                        execution_location.append("Partner Office")

                
                except Exception:
                    i += 1
                    continue   
            i += 1
        
        niam_input_template_df = pd.DataFrame(
            {
                "SL. No": range(1, len(requested_for_email) + 1),   # A
                "Request Type": request_type,                       # B
                "Node Managed By": node_managed_by,                 # C
                "Subtype": subtype,                                 # D
                "UID Type": uid_type,                               # E
                "Policy period": policy_period,                     # F
                "User Type": user_type,                             # G
                "Request IP>10 ?": request_ip,                      # H
                "Business Justification": business_justification,   # I
                "SR_CR_Start Date-Time": sr_cr_start_date_time,     # J
                "SR_CR_End Date-Time": sr_cr_end_date_time,         # K
                "NIAM Access Start Date": niam_access_start_date,   # L
                "NIAM Access END Date": niam_access_end_date,       # M
                "Execution Location": execution_location,           # N
                "SR OR CHANGE NO": sr_or_change_number,             # O 
                "Activity Title": activity_title,                  # P
                "NIAM Nodes": node_details,                         # R
                "Requested For(email)": requested_for_email,        # S
                "Activity Name": activity_name,                     # T
                "Project Name": project_name,                       # U
                "Request For": request_for,                         # V
                "Domain": domain,                                   # W
                "Access Type": access_type,                         # X
            }
        )
        
        niam_data_updater(
            niam_input_template_df,
            execution_date=date_ + timedelta(days=1)
        )
        
        niam_workbook_template_maker(niam_input_template_df, mail_id_worksheet_df, date_)
        return niam_workbook_path_for(date_)

        

# The "Fetch CRs" task (NIAM Template Database "Fetch CR" button). Kept aligned
# with views.FETCH_CRS_TASK_ID so this module can serve both NIAM flows:
#   id 7 = full NIAM Ticket Generation (strict eligibility)
#   id 8 = Fetch CRs — validate/rebuild SelectedDateTable for the selected
#          night's execution date and then add NIAM template rows for CRs whose
#          NIAM Ticket Required = Yes (include_all_crs=True). Existing NIAM rows
#          are always kept.
NIAM_GENERATE_TASK_ID = 7
FETCH_CRS_TASK_ID = 8


def _rebuild_selected_date_rows(execution_date, source):
    """Mirror the active master rows for one execution date into SelectedDateTable.

    ``selected_date_table`` only allows ONE active row per ``cr_no`` across the
    whole table (``unique_active_selected_table_cr_no``), while a CR can move to
    a different execution date in the master table. Replacing only this date's
    rows therefore left the CR's previous active row parked on the earlier date
    and the insert failed with "UNIQUE constraint failed: selected_date_table.cr_no".

    The rebuild is still scoped in the sense that unrelated CRs and dates are
    untouched, but any active row for a CR being written here is released first,
    whatever date it currently sits on.

    Args:
        execution_date: Date stored in ``SelectedDateTable.execution_date``.
        source: Iterable of row dicts (e.g. from ``MasterCRDatabase.values(...)``);
            empty/falsy source writes nothing after deleting the date's rows.

    Returns:
        int: Number of instances bulk-created (0 when ``source`` is empty).
            Duplicate ``cr_no`` entries in ``source`` are collapsed to the row
            with the largest ``(version or 0, id or 0)``.

    Raises:
        Exception: Database errors roll back the transaction and propagate.
    """
    with transaction.atomic(using="default"):
        SelectedDateTable.objects.using("default").filter(
            execution_date=execution_date
        ).delete()

        if not source:
            return 0

        valid_fields = {f.name for f in SelectedDateTable._meta.get_fields()}
        # Defensive dedupe: keep the newest master version per cr_no so a drifted
        # master table (two active rows for one CR) cannot break the insert.
        latest = {}
        for row in source:
            cr_no = row.get("cr_no")
            current = latest.get(cr_no)
            if current is None or (
                (row.get("version") or 0, row.get("id") or 0)
                > (current.get("version") or 0, current.get("id") or 0)
            ):
                latest[cr_no] = row

        instances = [
            SelectedDateTable(
                **{k: v for k, v in row.items() if k in valid_fields and k != "id"}
            )
            for row in latest.values()
        ]

        # Release the partial unique index slots these CRs may still hold on an
        # older execution date before inserting the fresh rows.
        SelectedDateTable.objects.using("default").filter(
            cr_no__in=list(latest), is_active=True
        ).delete()

        SelectedDateTable.objects.using("default").bulk_create(instances)
        return len(instances)


def fetch_crs_for_date(selected_date, GLOBAL_LOGS, timestamp_fn, runtime=None):
    """Validate the selected (night) date and (re)build that night's CRs.

    The app-wide convention is that the date picked in the UI is the *night*
    date: the CRs execute on the following day (execution_date = picked + 1),
    which is the window the NIAM access (22:00 -> 08:00) belongs to. This
    matches every other task module and ``filter_region_crs``.

    - No date           -> ValidationException ("Missing Date")
    - No CRs that night -> NotFoundException ("No Data")
    - Otherwise         -> scoped rebuild of SelectedDateTable for the execution
                           date from the active MasterCRDatabase rows.

    The synchronous presence gate in start_task surfaces those errors to the
    page as dialogs before this runs; this function is the task-side job.

    When neither ``SelectedDateTable`` nor ``MasterCRDatabase`` has active rows
    for the execution date, still returns ``Completed`` (``download_ready=False``,
    ``counts={"total_crs": niam_count, "execution_date": ...}``) if
    ``NIAMTicketGenerationTable`` already has rows for that execution date, so
    the page can keep showing them; otherwise raises ``NotFoundException`` with
    a hint when rows actually exist under ``picked_date`` itself. Otherwise
    rebuilds ``SelectedDateTable`` from master via ``_rebuild_selected_date_rows``
    and logs a deduplication note when ``written != len(source)``. Sets
    ``runtime["total_crs"]`` (to ``niam_count`` on the reuse path or ``len(source)``
    on rebuild) when ``runtime`` is supplied. Never sets ``download_ready=True``
    or writes a workbook itself.

    Args:
        selected_date: Night date string (``YYYY-MM-DD``) or date-parseable value.
        GLOBAL_LOGS: List appended in place with progress messages.
        timestamp_fn: Zero-argument callable returning a timestamp string.
        runtime: Optional runtime dict updated with ``total_crs``.

    Returns:
        dict: ``{"status": "Completed", "download_ready": False, "message": str,
            "counts": {"total_crs": int, "execution_date": "YYYY-MM-DD"}}``.

    Raises:
        ValidationException: ``"Missing Date"`` when ``selected_date`` is falsy,
            or ``"Invalid Date Format"`` on ValueError/TypeError during parsing.
        NotFoundException: ``"No Data"`` when no selected/master CRs and no
            existing NIAM rows exist for the execution date.
    """
    if not selected_date:
        raise ValidationException(
            "Please select a Date before fetching CRs.",
            title="Missing Date",
        )

    try:
        picked_date = dp.parse(selected_date).date()
    except (ValueError, TypeError):
        raise ValidationException(
            "Invalid date format. Use YYYY-MM-DD.",
            title="Invalid Date Format",
        )

    execution_date = picked_date + timedelta(days=1)

    GLOBAL_LOGS.append(
        f"Fetch CRs: night {picked_date.isoformat()} -> execution "
        f"{execution_date.isoformat()} ---- {timestamp_fn()}"
    )

    # If the CR tables have no rows for that execution date but NIAM rows were
    # already generated, there is nothing to rebuild: the page can still show
    # the existing NIAM rows.
    in_selected = SelectedDateTable.objects.filter(
        execution_date=execution_date, is_active=True
    ).exists()
    in_master = MasterCRDatabase.objects.filter(
        execution_date=execution_date, is_active=True
    ).exists()

    if not (in_selected or in_master):
        niam_count = NIAMTicketGenerationTable.objects.filter(
            execution_date=execution_date
        ).count()
        if niam_count:
            message = (
                f"{niam_count} existing NIAM row(s) found for {picked_date} "
                f"(execute {execution_date}); reusing them."
            )
            GLOBAL_LOGS.append(f"Fetch CRs: {message} ---- {timestamp_fn()}")
            if runtime is not None:
                runtime["total_crs"] = niam_count
            return {
                "status": "Completed",
                "download_ready": False,
                "message": message,
                "counts": {
                    "total_crs": niam_count,
                    "execution_date": execution_date.isoformat(),
                },
            }

        # Help the user when they picked the execution date instead of the
        # night date: the rows exist, just under a different (earlier) picker
        # value.
        picked_has_crs = (
            SelectedDateTable.objects.using("default").filter(
                execution_date=picked_date, is_active=True
            ).exists()
            or MasterCRDatabase.objects.using("default").filter(
                execution_date=picked_date, is_active=True
            ).exists()
            or NIAMTicketGenerationTable.objects.using("default").filter(
                execution_date=picked_date
            ).exists()
        )
        hint = (
            f" CRs exist for {picked_date} itself; select "
            f"{picked_date - timedelta(days=1)} as the night date to work on "
            f"that night."
            if picked_has_crs
            else ""
        )
        raise NotFoundException(
            f"No CR found for the night of {picked_date} (they execute on "
            f"{execution_date}).{hint}",
            title="No Data",
        )

    fields = settings.SELECTED_DATE_TABLE_FIELDS
    source = list(
        MasterCRDatabase.objects.filter(
            execution_date=execution_date, is_active=True
        ).values(*fields)
    )

    # Scoped rebuild: the execution date's rows are replaced atomically with
    # fresh rows built from the active MasterCRDatabase versions. Other dates
    # are untouched, except for the CRs being written here: their active rows
    # are released wherever they currently sit, because SelectedDateTable's
    # partial unique index allows only one active row per cr_no.
    #
    # NOTE: "id" is deliberately NOT copied from MasterCRDatabase — those ids
    # are the *master* table's keys and are not free in SelectedDateTable
    # (rows for other dates may already hold them). Letting the auto-pk assign
    # fresh ids avoids primary-key collisions (selected_date_table_pkey).
    written = _rebuild_selected_date_rows(execution_date, source)
    if written != len(source):
        GLOBAL_LOGS.append(
            "Fetch CRs: collapsed duplicate active master row(s) for "
            f"{len(source) - written} CR(s) on {execution_date} "
            f"---- {timestamp_fn()}"
        )

    if runtime is not None:
        runtime["total_crs"] = len(source)

    message = (
        f"{len(source)} CR(s) found for {picked_date} (execute {execution_date})."
    )
    GLOBAL_LOGS.append(f"Fetch CRs: {message} ---- {timestamp_fn()}")
    return {
        "status": "Completed",
        "download_ready": False,
        "message": message,
        "counts": {"total_crs": len(source), "execution_date": execution_date.isoformat()},
    }


def _niam_template_df_from_rows(rows):
    """Convert NIAMTicketGenerationTable rows into the 24-column RITM frame.

    Builds columns in ``NIAM_COLUMN_TO_FIELD_MAPPING`` order (24 columns, ending
    with ``NIAM Ticket Status`` in column X, unlike the 23-column frame from
    ``niam_input_initiator`` which omits ``NIAM Ticket Status``). Converts
    ``NIAM_DATETIME_FIELDS`` columns with ``pd.to_datetime(..., errors="coerce")``
    and renders timezone-aware values in ``Asia/Kolkata`` as naive local
    wall-clock datetimes so openpyxl can store them (NaT becomes blank in Excel).

    Args:
        rows: Iterable of dict-like model rows (e.g. ``QuerySet.values()`` output).

    Returns:
        pd.DataFrame: 24-column RITM DataFrame (empty frame with those columns when
            ``rows`` is empty).
    """
    df = pd.DataFrame(
        {
            column: [row.get(field) for row in rows]
            for column, field in NIAM_COLUMN_TO_FIELD_MAPPING.items()
        },
        columns=list(NIAM_COLUMN_TO_FIELD_MAPPING.keys()),
    )

    # Excel cannot store timezone-aware datetimes. Render the stored datetimes
    # in the app's local timezone (Asia/Kolkata) as naive wall-clock values,
    # matching the strings written by niam_input_initiator().
    for field in NIAM_DATETIME_FIELDS:
        column = NIAM_FIELD_TO_COLUMN.get(field)
        if column not in df.columns:
            continue
        series = pd.to_datetime(df[column], errors="coerce")
        if getattr(series.dt, "tz", None) is not None:
            series = series.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        df[column] = series

    return df


def _reuse_existing_niam_rows(rows, parsed_date, label, GLOBAL_LOGS, timestamp_fn):
    """Rebuild the dated workbook from NIAM rows that were generated previously.

    Existing NIAM rows are authoritative: they may contain values a user edited
    on the NIAM Template Database page, so they are never re-derived from the
    CR tables (which would overwrite those edits).

    Converts ``rows`` with ``_niam_template_df_from_rows`` and rewrites the
    workbook under ``file_lock(niam_workbook_path_for(parsed_date))`` (lock
    acquired with default timeout) using ``mail_id_worksheet_df_maker()``. Any
    exception during lock acquisition or workbook writing is caught and logged
    and reported with ``download_ready=False`` (database rows are unaffected).

    Args:
        rows: Existing ``NIAMTicketGenerationTable`` row dicts for the night.
        parsed_date: Night date as a ``datetime``.
        label: Human-readable night date label used in messages (``YYYY-MM-DD``).
        GLOBAL_LOGS: Log list appended in place.
        timestamp_fn: Zero-argument timestamp callable.

    Returns:
        dict: ``status="Completed"`` result with ``download_ready=True``,
            ``download_name=str(workbook_file)`` and ``message`` on success, or
            ``download_ready=False`` and a non-fatal message when writing fails
            (``download_name`` omitted in the failure shape).
    """
    execution_date = (parsed_date + timedelta(days=1)).date()
    GLOBAL_LOGS.append(
        f"NIAM: {len(rows)} existing row(s) found in NIAMTicketGenerationTable "
        f"for execution {execution_date}; reusing them ---- {timestamp_fn()}"
    )

    try:
        with file_lock(niam_workbook_path_for(parsed_date)):
            workbook_file = niam_workbook_template_maker(
                _niam_template_df_from_rows(rows),
                mail_id_worksheet_df_maker(),
                parsed_date,
            )
    except Exception as exc:  # workbook is optional; the page data is already there
        GLOBAL_LOGS.append(
            f"NIAM: could not rewrite the workbook from existing rows: {exc} "
            f"---- {timestamp_fn()}"
        )
        return {
            "status": "Completed",
            "download_ready": False,
            "message": (
                f"{len(rows)} existing NIAM row(s) found for {label}; "
                "the workbook could not be rewritten."
            ),
        }

    GLOBAL_LOGS.append(
        f"NIAM ticket workbook rebuilt from existing rows: {workbook_file} "
        f"---- {timestamp_fn()}"
    )
    return {
        "status": "Completed",
        "download_ready": True,
        "download_name": str(workbook_file),
        "message": f"{len(rows)} existing NIAM row(s) reused for {label}.",
    }


def _niam_cr_source_candidates(execution_date):
    """Yield ("SelectedDateTable"|"MasterCRDatabase", rows) for the date.

    Reads go to the master DB: this runs in the same pipeline that has just
    rebuilt SelectedDateTable, so it must not race replication lag.

    Reads active rows (``is_active=True``) for ``execution_date`` on ``"default"``
    using ``settings.SELECTED_DATE_TABLE_FIELDS`` and yields non-empty sources in
    priority order: ``SelectedDateTable`` first, then ``MasterCRDatabase`` as a
    fallback (even when ``SelectedDateTable`` already yielded rows, so callers
    can try it if ``SelectedDateTable`` rows filter down to empty).

    Args:
        execution_date: Execution date (``date`` or ``datetime``) to query.

    Yields:
        Tuple[str, list]: Source label and list of row dicts (never yields empty lists).
    """
    fields = settings.SELECTED_DATE_TABLE_FIELDS

    selected_rows = list(
        SelectedDateTable.objects.using("default").filter(
            execution_date=execution_date, is_active=True
        ).values(*fields)
    )
    if selected_rows:
        yield "SelectedDateTable", selected_rows

    # Always keep MasterCRDatabase as a fallback: SelectedDateTable may be
    # missing or stale for a date even when the master rows exist.
    master_rows = list(
        MasterCRDatabase.objects.using("default").filter(
            execution_date=execution_date, is_active=True
        ).values(*fields)
    )
    if master_rows:
        yield "MasterCRDatabase", master_rows


def _filter_niam_eligible(df, cr_whitelist, include_all=False):
    """Apply the NIAM eligibility rules to a SelectedDate-shaped DataFrame.

    With ``include_all=True`` only CRs flagged ``NIAM Ticket Required = Yes``
    are kept (used by "Fetch CRs" so the NIAM Template Database page is scoped
    to CRs that need a ticket, even when their node details are still blank).
    Strict ticket generation keeps ``include_all=False``.

    Comparison uses ``_norm_series`` (strips non-breaking/zero-width spaces,
    strips whitespace, casefolds). In ``include_all=True`` mode, ``cr_whitelist``
    is ignored and a missing flag column returns an empty slice. In strict mode,
    requires columns ``CR No``, ``Planning Status``, ``NIAM Ticket Required
    (Yes/No)``, ``NIAM Node Type`` (otherwise empty slice), keeps rows with
    ``planning_status == "planned"``, flag ``"yes"``, and non-empty
    ``NIAM Node Type`` not in ``nan``/``tempna``/``na``, and applies
    ``cr_whitelist`` only when that list/set is non-empty (truthy).

    Args:
        df: Planning DataFrame (None or empty returned as-is).
        cr_whitelist: Optional iterable of allowed CR numbers (strict mode only).
        include_all: Use only the ``NIAM Ticket Required = Yes`` gate.

    Returns:
        pd.DataFrame: Filtered view (caller treats it as read-only).
    """
    if df is None or df.empty:
        return df

    if include_all:
        column = "NIAM Ticket Required (Yes/No)"
        if column not in df.columns:
            return df.iloc[0:0]
        return df.loc[_norm_series(df[column]).eq("yes")]

    required_columns = {
        "CR No",
        "Planning Status",
        "NIAM Ticket Required (Yes/No)",
        "NIAM Node Type",
    }
    if not required_columns.issubset(df.columns):
        return df.iloc[0:0]

    planning_status_norm = _norm_series(df["Planning Status"])
    niam_cr_norm = _norm_series(df["NIAM Ticket Required (Yes/No)"])
    niam_node_type = _norm_series(df["NIAM Node Type"])

    filtered = df.loc[
        (planning_status_norm.eq("planned") & niam_cr_norm.eq("yes"))
        & (niam_node_type.astype(str).str.strip().map(len) > 0)
        & (
            ~niam_node_type.astype(str)
            .str.strip()
            .str.lower()
            .isin(["nan", "tempna", "na"])
        )
    ]

    if cr_whitelist:
        filtered = filtered.loc[
            filtered["CR No"].astype(str).str.strip().isin(cr_whitelist)
        ]

    return filtered


# Statuses that mean no ticket was raised yet, so the row may be pruned when
# its CR is not marked NIAM Ticket Required = Yes. A Success status (or the
# raised RITM number stored in the same column) is always kept.
_UNRAISED_NIAM_STATUSES = {"", "failure", "failed", "na", "nan", "n/a", "none"}


def _niam_required_cr_numbers(execution_date):
    """CRs explicitly marked ``NIAM Ticket Required = Yes`` for the date.

    Reads both SelectedDateTable and MasterCRDatabase (Region CRs edits the
    master; fetch mirrors it into SelectedDateTable) and treats a CR as
    required if either table says Yes.

    Only active rows (``is_active=True``) for ``execution_date`` on ``"default"``
    are considered; ``niam_ticket_required`` is compared case-insensitively after
    stripping against ``"yes"``.

    Args:
        execution_date: Execution date to look up.

    Returns:
        set: Normalised CR numbers (``str(cr).strip().casefold()``), excluding blanks.
    """
    required = set()
    for model in (SelectedDateTable, MasterCRDatabase):
        for cr, flag in (
            model.objects.using("default")
            .filter(execution_date=execution_date, is_active=True)
            .values_list("cr_no", "niam_ticket_required")
        ):
            if str(flag or "").strip().lower() == "yes":
                key = str(cr or "").strip().casefold()
                if key:
                    required.add(key)
    return required


def _prune_niam_rows_not_required(execution_date):
    """Keep only NIAM rows that are still required or already raised.

    A row survives when either:

    1. its CR is marked ``NIAM Ticket Required = Yes`` in Region CRs
       (MasterCRDatabase/SelectedDateTable), or
    2. it already carries a raised ticket status (Success / RITM number).

    Every other row for the date is removed, whether the flag says No, ``-``
    or is missing.

    A status is considered unraised when its stripped lower-case value is in
    ``_UNRAISED_NIAM_STATUSES`` (``""``, ``"failure"``, ``"failed"``, ``"na"``,
    ``"nan"``, ``"n/a"``, ``"none"``); every other status string (including
    ``"Success"`` or a RITM number) counts as raised and is always kept. Deletes
    matching unraised rows in one ``default`` transaction and calls
    ``renumber_niam_sno(execution_date, using="default", compact=True)`` when
    anything was deleted.

    Args:
        execution_date: Execution date whose NIAM rows are pruned.

    Returns:
        Tuple[int, int]: ``(removed_count, kept_raised_count)``. Note
            ``removed`` comes from Django ``QuerySet.delete()``, which may count
            cascading related objects if any exist on the model.

    Raises:
        Exception: Database errors roll back the deletion transaction.
    """
    required = _niam_required_cr_numbers(execution_date)

    removable_ids = []
    kept_raised = 0
    rows = (
        NIAMTicketGenerationTable.objects.using("default")
        .filter(execution_date=execution_date)
        .values("id", "sr_or_change_number", "niam_ticket_status")
    )
    for row in rows:
        status = str(row.get("niam_ticket_status") or "").strip().lower()
        if status not in _UNRAISED_NIAM_STATUSES:
            kept_raised += 1
            continue
        cr_key = str(row.get("sr_or_change_number") or "").strip().casefold()
        if cr_key in required:
            continue
        removable_ids.append(row["id"])

    removed = 0
    if removable_ids:
        with transaction.atomic(using="default"):
            removed, _ = (
                NIAMTicketGenerationTable.objects.using("default")
                .filter(id__in=removable_ids)
                .delete()
            )
            if removed:
                renumber_niam_sno(execution_date, using="default", compact=True)
    return removed, kept_raised


def _publish_niam_workbook(workbook_file, night_date, regions):
    """Copy the RITM Input workbook into every selected region folder.

    The workbook holds every NIAM row for the night, so the copies are
    identical. Save Changes resolves the workbook by each row's region, which
    needs the file to exist in that region's folder.

    No-op when ``workbook_file`` is falsy or not an existing file. Iterates
    ``selected_region_names(regions)`` (only recognised keys: north, west, east,
    south; empty when ``regions`` is None or has only unknown/all values),
    creates target parent folders and copies with ``shutil.copy2`` under
    ``file_lock(target)``, skipping targets that resolve to the source path.

    Args:
        workbook_file: Source workbook path string (from ``generate_niam_input``).
        night_date: Night date/datetime used by ``niam_template_path_for``.
        regions: Selected region values.

    Returns:
        None.

    Raises:
        OSError: Filesystem copy/lock errors other than ``file_lock`` timeouts
            propagate to ``run_task`` (not caught inside ``run_task``).
    """
    if not workbook_file:
        return
    source = Path(str(workbook_file))
    if not source.is_file():
        return
    for region_name in selected_region_names(regions):
        target = niam_template_path_for(night_date, region=region_name)
        try:
            if target.resolve() == source.resolve():
                continue
        except OSError:
            pass
        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(target):
            shutil.copy2(source, target)


def generate_niam_input(
    night_date,
    GLOBAL_LOGS=None,
    timestamp_fn=None,
    runtime=None,
    include_all_crs=False,
):
    """Build the NIAM input template for the night date ``night_date`` and:

      * upsert template rows (one row per CR, holding its full node list) into
        NIAMTicketGenerationTable, and
      * (re)write the dated RITM workbook
        (RITM Input_PS_Core_<night_date>.xlsx).

    Source priority (execution date = ``night_date`` + 1):

      1. NIAMTicketGenerationTable rows already generated for that date: reuse
         them as-is (including any user edits) and only rebuild the workbook.
      2. SelectedDateTable rows for that execution date.
      3. MasterCRDatabase rows for that execution date.

    This is the single implementation shared by the "NIAM Ticket Generator"
    task (id 7) and the NIAM page's "Fetch CR" task (id 8).

    ``include_all_crs=True`` is the "Fetch CR" flow: only CRs flagged
    ``NIAM Ticket Required = Yes`` are considered, existing NIAM rows are kept
    as-is (including rows whose ticket was never raised), and template rows are
    added only for Yes CRs that do not have a row yet. Strict generation (id 7)
    keeps the full eligibility gate (planned + Yes + NIAM Node Type set, plus
    node names from Node Details needed by ``niam_input_initiator``).

    Detailed flow and edge behaviour:

    * Normalises ``night_date`` (str via ``dp.parse``, ``date`` via
      ``datetime.combine``) to a ``datetime``; ``execution_date = night + 1 day``.
    * Always prunes ``NIAMTicketGenerationTable`` first via
      ``_prune_niam_rows_not_required`` (keeping still-required or raised rows).
    * Reuses existing NIAM rows immediately in strict mode; in ``include_all_crs``
      mode it still checks for additional Yes CRs and later rewrites the workbook
      from ALL NIAM rows for the execution date so new rows and existing edits
      appear together.
    * Candidate filter uses ``cr_wise_status_df_maker`` (when ``NIAM_Ticket``
      column exists, excludes ``"success"`` values; when ``cr_wise_status_df`` is
      empty, strict mode returns ``empty_result`` while ``include_all_crs``
      proceeds with an empty ``to_be_filter_crs`` that applies no CR whitelist).
      Tries ``_niam_cr_source_candidates`` in order and stops at the first source
      yielding a non-empty filtered frame.
    * Updates ``runtime["total_crs"] = len(selected_data_df)`` (new candidate CR
      count, not total DB row count) when ``runtime`` is passed, builds dropdown
      lookup frames and calls ``niam_input_initiator`` inside
      ``file_lock(niam_workbook_path_for(parsed_date))`` (path uses
      ``active_region``). Only ``TimeoutError`` from this first locked block is
      caught (returns ``status="Failed"``); later workbook rebuild lock/write
      errors are logged and non-fatal.

    Args:
        night_date: Night date string, ``date`` or ``datetime``.
        GLOBAL_LOGS: Optional log list (new list when None).
        timestamp_fn: Optional timestamp callable (defaults to ``_timestamp``).
        runtime: Optional runtime dict updated with ``total_crs``.
        include_all_crs: True for Fetch CRs additive flow, False for strict.

    Returns:
        dict: Shape follows the dashboard task runner convention with ``status``
        (``"Completed"`` or ``"Failed"``), ``download_ready`` and ``message``, plus
        ``download_name`` when ``download_ready=True``:

        * Workbook written (or reused) successfully: ``status="Completed"``,
          ``download_ready=True``, ``download_name=str(workbook_file)``.
        * No eligible/new CRs (and nothing reusable): ``status="Completed"``,
          ``download_ready=False``, ``message`` explaining why (``download_name``
          and ``counts`` omitted).
        * Initial workbook ``file_lock`` timeout: ``status="Failed"``,
          ``download_ready=False``, lock-failure ``message``.
        * Reuse path where workbook rewrite failed: ``status="Completed"``,
          ``download_ready=False``, explanatory ``message``.

    Raises:
        ValueError: When a string ``night_date`` cannot be parsed by ``dateutil``.
        Exception: Database or workbook errors other than the handled lock timeout
            / reuse-write / post-build-rewrite cases propagate.
    """
    if GLOBAL_LOGS is None:
        GLOBAL_LOGS = []
    timestamp_fn = timestamp_fn or _timestamp

    parsed_date = night_date
    if isinstance(parsed_date, str):
        parsed_date = dp.parse(parsed_date)
    if not isinstance(parsed_date, datetime):
        parsed_date = datetime.combine(parsed_date, datetime.min.time())

    execution_date = (parsed_date + timedelta(days=1)).date()
    label = f"{parsed_date.date()}"

    empty_result = {
        "status": "Completed",
        "download_ready": False,
        "message": (
            f"No CRs found for {label}."
            if include_all_crs
            else f"No NIAM tickets were required for {label}."
        ),
    }

    # Keep only NIAM rows whose CR is still marked "NIAM Ticket Required =
    # Yes" or that already have a raised ticket. Applies to both fetch and
    # strict generation so the page cannot keep showing a CR that no longer
    # needs one.
    pruned, kept_raised = _prune_niam_rows_not_required(execution_date)
    if pruned or kept_raised:
        GLOBAL_LOGS.append(
            f"NIAM: {pruned} row(s) removed because their CR is not marked "
            f"NIAM Ticket Required=Yes"
            + (
                f"; {kept_raised} raised row(s) kept"
                if kept_raised
                else ""
            )
            + f" ---- {timestamp_fn()}"
        )

    # 1) Existing NIAM rows are authoritative and are always shown on the page,
    #    whether the ticket was raised or not, because they may contain manual
    #    edits. One row per CR now holds the full node list, so there is no
    #    blank-node placeholder to exclude.
    existing_qs = NIAMTicketGenerationTable.objects.using("default").filter(
        execution_date=execution_date
    )
    existing_niam_rows = list(existing_qs.values())
    existing_cr_numbers = {
        str(row.get("sr_or_change_number") or "").strip()
        for row in existing_niam_rows
        if str(row.get("sr_or_change_number") or "").strip()
    }
    if existing_niam_rows and not include_all_crs:
        return _reuse_existing_niam_rows(
            existing_niam_rows, parsed_date, label, GLOBAL_LOGS, timestamp_fn
        )

    cr_wise_status_df = cr_wise_status_df_maker(parsed_date)
    if cr_wise_status_df is None or cr_wise_status_df.empty:
        GLOBAL_LOGS.append(
            f"NIAM: no CRWiseStatus rows for execution {execution_date} "
            f"---- {timestamp_fn()}"
        )
        if not include_all_crs:
            return empty_result
        to_be_filter_crs = []
    else:
        # NIAM_Ticket column removed; treat all as not success
        if "NIAM_Ticket" in cr_wise_status_df.columns:
            cr_wise_status_df["NIAM_Ticket"] = (
                cr_wise_status_df["NIAM_Ticket"]
                .fillna("")
                .astype(str)
                .str.strip()
                .str.lower()
            )
            cr_wise_status_df = cr_wise_status_df.loc[
                cr_wise_status_df["NIAM_Ticket"] != "success"
            ]
        # else include all CRs from cr_wise_status_df

        # An empty list is falsy, so _filter_niam_eligible then applies no CR whitelist.
        to_be_filter_crs = list(
            cr_wise_status_df["cr_no"].astype(str).str.strip().unique()
        )

    # 2) SelectedDateTable first, 3) MasterCRDatabase as the fallback.
    selected_data_df = None
    used_source = None
    for source_name, rows in _niam_cr_source_candidates(execution_date):
        candidate_df = selected_date_df_maker(rows)
        if candidate_df is None or candidate_df.empty:
            continue

        filtered_df = _filter_niam_eligible(
            candidate_df, to_be_filter_crs, include_all=include_all_crs
        )
        if include_all_crs:
            GLOBAL_LOGS.append(
                f"NIAM: {source_name} has {len(rows)} CR(s) for execution "
                f"{execution_date}; {len(filtered_df)} have NIAM Ticket "
                f"Required=Yes ---- {timestamp_fn()}"
            )
        else:
            GLOBAL_LOGS.append(
                f"NIAM: {source_name} has {len(rows)} CR(s) for execution "
                f"{execution_date}; {len(filtered_df)} pass the NIAM filters "
                f"(planned + NIAM Ticket Required=yes + NIAM Node Type set) "
                f"---- {timestamp_fn()}"
            )
        if not filtered_df.empty:
            selected_data_df = filtered_df
            used_source = source_name
            break

    if selected_data_df is None or selected_data_df.empty:
        if include_all_crs:
            GLOBAL_LOGS.append(
                f"NIAM: no CRs with NIAM Ticket Required=Yes in "
                f"SelectedDateTable or MasterCRDatabase for execution "
                f"{execution_date} ---- {timestamp_fn()}"
            )
            empty_result["message"] = (
                f"No CRs with NIAM Ticket Required=Yes found for {label}."
            )
            if existing_niam_rows:
                return _reuse_existing_niam_rows(
                    existing_niam_rows, parsed_date, label, GLOBAL_LOGS, timestamp_fn
                )
            return empty_result

        GLOBAL_LOGS.append(
            f"NIAM: no CRs eligible for the template in SelectedDateTable or "
            f"MasterCRDatabase for execution {execution_date} "
            f"---- {timestamp_fn()}"
        )
        return empty_result

    if include_all_crs:
        # Keep every existing NIAM row untouched; add rows only for Yes CRs
        # that are not represented in NIAMTicketGenerationTable yet.
        already_present = (
            selected_data_df["CR No"].astype(str).str.strip().isin(existing_cr_numbers)
        )
        selected_data_df = selected_data_df.loc[~already_present]
        if selected_data_df.empty:
            GLOBAL_LOGS.append(
                f"NIAM: all {len(existing_cr_numbers)} NIAM CR(s) for execution "
                f"{execution_date} already have template rows; nothing to add "
                f"---- {timestamp_fn()}"
            )
            if existing_niam_rows:
                return _reuse_existing_niam_rows(
                    existing_niam_rows, parsed_date, label, GLOBAL_LOGS, timestamp_fn
                )
            return empty_result

    if runtime is not None:
        runtime["total_crs"] = len(selected_data_df)

    # The hidden "Mail_ID_Worksheet" frame supplies the Change Responsible ->
    # Mail ID lookup, the Circle -> NIAM Circle mapping, and the five dropdown
    # lists used by the generated workbook.
    mail_id_df = mail_id_worksheet_df_maker()
    niam_circle_df = niam_circle_df_maker()

    # Serialise generation for the same execution date: the workbook path is
    # shared by date, so two users generating for the same day must not write
    # it at the same time.
    workbook_file = None
    try:
        with file_lock(niam_workbook_path_for(parsed_date)):
            workbook_file = niam_input_initiator(
                selected_data_df,
                mail_id_df,
                niam_circle_df,
                parsed_date,
                include_all_crs=include_all_crs,
            )
    except TimeoutError as exc:
        return {
            "status": "Failed",
            "download_ready": False,
            "message": f"Could not lock the NIAM workbook for {label}: {exc}",
        }

    if workbook_file and Path(workbook_file).exists():
        if include_all_crs:
            # The workbook was just written from the *newly added* rows only.
            # Rewrite it from every NIAM row for the date so the download keeps
            # the existing rows (and their manual edits) too.
            all_rows = list(
                NIAMTicketGenerationTable.objects.using("default").filter(
                    execution_date=execution_date
                ).values()
            )
            try:
                with file_lock(niam_workbook_path_for(parsed_date)):
                    rebuilt_file = niam_workbook_template_maker(
                        _niam_template_df_from_rows(all_rows),
                        mail_id_df,
                        parsed_date,
                    )
                if rebuilt_file:
                    workbook_file = rebuilt_file
            except Exception as exc:
                GLOBAL_LOGS.append(
                    f"NIAM: could not rebuild the workbook from all rows: {exc} "
                    f"---- {timestamp_fn()}"
                )

        GLOBAL_LOGS.append(
            f"NIAM ticket workbook generated from {used_source}: "
            f"{workbook_file} ---- {timestamp_fn()}"
        )
        if include_all_crs:
            message = (
                f"Added {len(selected_data_df)} NIAM CR(s) with NIAM Ticket "
                f"Required=Yes for {label} ({used_source})."
            )
        else:
            message = f"NIAM ticket generated for {label} ({used_source})."
        return {
            "status": "Completed",
            "download_ready": True,
            "download_name": str(workbook_file),
            "message": message,
        }

    return empty_result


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
    """Entry point for NIAM task 7 (``NIAM Ticket Generation``) and task 8 (``Fetch CRs``).

    Full flow:
        1. Ensures ``GLOBAL_LOGS`` list and ``timestamp_fn`` (default ``_timestamp``),
           sets ``runtime["status"] = "Running"`` and ``download_ready = False``.
        2. Computes ``night`` as ``dp.parse(str(selected_date))`` when
           ``selected_date`` is truthy else ``datetime.now()``; sets
           ``active_region = primary_region(regions)`` and records the
           primary-region RITM Input path in ``runtime["niam_template_path"]``.
           Resets password/OTP values without replacing ``make_runtime`` events.
        3. Dispatches on ``task.get("id")``:
           * ``8`` (``FETCH_CRS_TASK_ID``): runs ``fetch_crs_for_date`` (raises on
             missing/invalid date or no data; returns early on its non-Completed
             dict result if ever returned), then ``generate_niam_input(...,
             include_all_crs=True)``, copies the resulting workbook (when present)
             to each selected region via ``_publish_niam_workbook`` and sets
             ``gen_result["counts"] = fetch_result.get("counts", {})``.
           * ``7`` (``NIAM_GENERATE_TASK_ID``): runs strict ``generate_niam_input``
             (default ``include_all_crs=False``) and calls
             ``_publish_niam_workbook`` on its ``download_name``.
           * Any other id: appends an unexpected-id notice to ``GLOBAL_LOGS`` and
             returns strict ``generate_niam_input`` WITHOUT calling
             ``_publish_niam_workbook`` (``active_region`` still gets the file if
             written).

    Playwright / ITSM / NIAM usage:
        None. No browser is launched and no ITSM or NIAM portal login is performed
        in this task; it builds Excel templates and database rows only. NIAM portal
        ticket raising is task 9.

    File writes:
        Writes ``RITM Input_PS_Core_<dd_Mon_yyyy>.xlsx`` (sheets ``RITM_INPUT`` and
        hidden ``Mail_ID_Worksheet``) under ``niam_template_path_for`` for
        ``active_region`` and, for task ids 7 and 8, copies it into each known
        selected region folder under ``NIAM_Excel_files``. Mutates
        ``SelectedDateTable`` (task 8 rebuild) and ``NIAMTicketGenerationTable``
        (prune, upsert, renumber).

    Runtime status values:
        Sets ``runtime["status"]`` to ``"Running"`` and never sets a terminal value
        itself. The outer ``views.start_task`` ``_runner`` sets final
        ``runtime["status"]`` from ``result.get("status", "Completed")`` on return
        (``"Completed"`` or ``"Failed"`` from the lock-timeout branch) or to
        ``"Failed"`` when an exception (including ``ValidationException`` /
        ``NotFoundException`` raised from task 8's ``fetch_crs_for_date``) escapes.
        After return, ``views._runner`` treats tasks 7 and 8 as non-region tasks
        (neither is in ``REGION_TASK_IDS = (1, 2, 3, 4, 5, 9)``) and copies a
        non-empty ``download_name`` into the private run directory via
        ``task_runtime.isolate_output``.

    Args:
        request: Django request (unused; accepted for runner signature).
        task: Task definition dict (``task.get("id")`` selects flow; ``task`` is
            expected to be a dict by ``start_task``).
        runtime: Mutable per-run runtime dictionary.
        GLOBAL_LOGS: Log list appended in place (new list when None).
        timestamp_fn: Optional timestamp callable.
        selected_date: Night date string (``YYYY-MM-DD``). Required for task 8;
            for other branches a missing/None value fails in ``generate_niam_input``
            when no existing NIAM rows shortcut it (``datetime.combine(None, ...)``).
        user_email: Unused (accepted for runner signature compatibility).
        user_name: Unused (accepted for runner signature compatibility).
        regions: Selected region names/keys for ``active_region`` and fan-out.

    Returns:
        dict: Result from ``fetch_crs_for_date`` (only if non-Completed),
            ``generate_niam_input`` (possibly with ``counts`` added for task 8),
            with keys ``status``, ``download_ready``, ``message`` and optional
            ``download_name`` / ``counts``.

    Raises:
        ValidationException: Task 8 missing/invalid ``selected_date``.
        NotFoundException: Task 8 finds no CRs and no existing NIAM rows.
        ValueError: Unparseable ``selected_date`` in ``dp.parse``.
        Exception: Unhandled database, lock (outside handled blocks) or filesystem
            errors propagate to the task runner.
    """
    global glogs, active_region
    if GLOBAL_LOGS is None:
        GLOBAL_LOGS = []
    timestamp_fn = timestamp_fn or _timestamp

    runtime["status"] = "Running"
    runtime["download_ready"] = False

    # This module is loaded fresh for every run, so its globals are private to
    # this run. The workbook itself is region-based; per-user isolation remains
    # in the browser session files and TaskRun ownership.
    night = dp.parse(str(selected_date)) if selected_date else datetime.now()
    active_region = primary_region(regions)
    runtime["niam_template_path"] = str(
        niam_workbook_path_for(night, region=active_region)
    )

    # Password/OTP events come from make_runtime() and are never replaced.
    runtime["password_required"] = False
    runtime["password"] = None
    runtime["otp_required"] = False
    runtime["otp"] = None

    # "Fetch CR" (task id 8, NIAM Template Database page): fetch the selected
    # night's CRs, then add template rows for the CRs flagged
    # "NIAM Ticket Required = Yes". Existing NIAM rows are always kept.
    if task.get("id") == FETCH_CRS_TASK_ID:
        fetch_result = fetch_crs_for_date(
            selected_date=selected_date,
            GLOBAL_LOGS=GLOBAL_LOGS,
            timestamp_fn=timestamp_fn,
            runtime=runtime,
        )
        if fetch_result.get("status") != "Completed":
            return fetch_result

        gen_result = generate_niam_input(
            selected_date,
            GLOBAL_LOGS=GLOBAL_LOGS,
            timestamp_fn=timestamp_fn,
            runtime=runtime,
            include_all_crs=True,
        )
        _publish_niam_workbook(gen_result.get("download_name"), night, regions)
        gen_result["counts"] = fetch_result.get("counts", {})
        return gen_result

    # Task id 7: strict NIAM Ticket Generation on its own. Only CRs that are
    # planned, require a NIAM ticket, and have a node type/node list produce
    # rows; existing rows are reused.
    if task.get("id") == NIAM_GENERATE_TASK_ID:
        gen_result = generate_niam_input(
            selected_date,
            GLOBAL_LOGS=GLOBAL_LOGS,
            timestamp_fn=timestamp_fn,
            runtime=runtime,
        )
        _publish_niam_workbook(gen_result.get("download_name"), night, regions)
        return gen_result

    # Any other id must not silently change NIAM data: run the safe strict path
    # and make the unexpected dispatch visible in the task log.
    GLOBAL_LOGS.append(
        f"NIAM: unexpected task id {task.get('id')!r}; running strict "
        f"generation ---- {timestamp_fn()}"
    )
    return generate_niam_input(
        selected_date,
        GLOBAL_LOGS=GLOBAL_LOGS,
        timestamp_fn=timestamp_fn,
        runtime=runtime,
    )
