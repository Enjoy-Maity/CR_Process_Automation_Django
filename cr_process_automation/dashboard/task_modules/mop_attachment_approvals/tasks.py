"""MOP Attachment & Approvals automation (task 5, ``MOP Attachment & Approvals``).

Attaches Method of Procedure (MOP) links in ITSM (BMC Remedy) for planned CRs of
the selected night whose ``Install_Test_Plan_Downloads`` step is not marked
``"Success"``, and writes per-region MOP attachment status workbooks. Although
``cr_approval_func`` is defined in this module, ``run_task`` currently calls only
``mop_attachment_func`` (the ``cr_approval_func`` call in ``run_task`` is
commented out).

Inputs:
    ``selected_date`` (night date; CRs execute ``date + 1 day``), ``regions``
    (selected region keys), active ``SelectedDateTable`` rows (rebuilt from
    ``MasterCRDatabase`` when none exist for the execution date),
    ``CRWiseStatus`` rows, ``UserManagement`` (employee signum for ``user_email``)
    and the protocol-to-MOP-link inventory workbook named by environment variable
    ``MOP_ATTACHMENT_INVENTORY_SHEET`` (``MOP_Link`` sheet, columns ``Protocol``
    and ``MOP Link``). ITSM login uses ``pcm.session_maker`` (password/OTP entered
    via ``runtime`` events) and a per-run session storage-state file from
    ``pcm.get_itsm_session_file_path(runtime)``.

Outputs (files written):
    Per-region ``MOP_Attachment_Approval_status_<region>.xlsx`` workbooks at the
    path formatted from ``MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE`` with
    ``task_date_label(5, date_)`` (``%d-%b-%y``) and region
    (``HOST_DOWNLOAD_FOLDER/<dd-Mon-yy>/MOP_Attachment_Approvals/<region>/``).
    Worksheet name is ``MOP Attachment and CR Approval`` with columns ``CR No``,
    ``Risk``, ``Region``, ``Circle``, ``Activity Description``,
    ``MOP Attachment Status`` (and ``CR Approval Status`` when the approval
    helper is used). A per-run ITSM session JSON file is written on login and
    deleted by ``pcm.session_breaker`` on teardown.

Side effects:
    Mutates ``CRWiseStatus.MOP_Attachment`` (``"Success"`` / ``"Failed"``) and, for
    invalid protocols, ``CRWiseStatus.status`` (``"Failed"``) on the ``default``
    database. When ``SelectedDateTable`` has no active rows for the execution
    date, deletes ALL rows in ``SelectedDateTable`` and bulk-inserts from
    ``MasterCRDatabase``. Launches headed Chromium browsers (up to 5 worker
    threads) against ITSM, logs out and removes the ITSM session file via
    ``pcm.session_breaker``, mutates ``runtime`` and ``GLOBAL_LOGS``, and uses
    module-level queues and ``cr_to_*`` lookup dictionaries (the task runner
    loads a fresh module object per run, isolating these globals).
"""

import os
import traceback
import numpy as np
import pandas as pd
import dateutil.parser as dp
from collections import defaultdict
from queue import Queue
from threading import Thread, Event
from concurrent.futures import ThreadPoolExecutor
from dashboard.task_modules.dependencies import batch_methods as bm
from playwright.sync_api import sync_playwright
from datetime import datetime, timedelta, date
from typing import Dict, AnyStr, Tuple, List, Optional
from django.conf import settings
from django.http import JsonResponse
from django.db import transaction
from dashboard.views import _timestamp, _make_serializable
from dashboard.task_modules.dependencies import playwright_common_methods_ as pcm
from dashboard.task_modules.dependencies.extra_dependencies import (
    # sync_replica_task, 
    selected_date_df_maker,
    cr_wise_status_df_maker
    )
from dashboard.task_modules.dependencies.excel_modifier import ExcelModifier
from dashboard.models import CRWiseStatus, SelectedDateTable, MasterCRDatabase, UserManagement
from dashboard.utils.region_paths import (
    DEFAULT_REGION,
    format_env_path,
    primary_region,
    selected_region_names,
    task_date_label,
)



glogs = None
cr_approval_queue = None
mop_attachment_queue = None
cr_to_circle_dict = None
cr_to_risk_dict = None
cr_to_region_dict = None
cr_to_activity_description_dict = None


def mop_attachment_and_cr_approval_sheet_maker(validation_file_path: AnyStr, required_sheet_name: AnyStr, dictionary: Dict[AnyStr, AnyStr]) -> None:
    """Replace or create a status worksheet seeded with CR metadata.

    Builds one row per key of ``dictionary`` with ``CR No`` and ``Circle``,
    ``Risk``, ``Region``, ``Activity Description`` looked up from the module-level
    ``cr_to_*`` dictionaries (empty string fallback). Both ``MOP Attachment
    Status`` and ``CR Approval Status`` are initialised to ``"Not Initiated"``.
    Writes with openpyxl in append mode and ``if_sheet_exists="replace"``, so an
    existing sheet with ``required_sheet_name`` is replaced.

    Args:
        validation_file_path: Existing workbook path to update.
        required_sheet_name: Worksheet title to write/replace.
        dictionary: Mapping whose keys are the CR numbers to list (values unused).

    Returns:
        None.

    Raises:
        OSError: If the workbook cannot be opened or saved.
    """
    global cr_to_circle_dict, cr_to_risk_dict, cr_to_region_dict
    global cr_to_activity_description_dict
    
    keys = list(dictionary.keys())
    
    # required_columns
    #     "CR No",
    #     "Risk",
    #     "Region",
    #     "Circle",
    #     "Activity Description"
    
    required_crs = list(dictionary)
    
    summary_df_dict = defaultdict(list)
    
    for cr in required_crs:
        summary_df_dict["CR No"].append(cr)
        summary_df_dict["Circle"].append(cr_to_circle_dict.get(cr, ""))
        summary_df_dict["Risk"].append(cr_to_risk_dict.get(cr, ""))
        summary_df_dict["Region"].append(cr_to_region_dict.get(cr, ""))
        summary_df_dict["Activity Description"].append(cr_to_activity_description_dict.get(cr, ""))
        summary_df_dict["MOP Attachment Status"].append("Not Initiated")
        summary_df_dict["CR Approval Status"].append("Not Initiated")
    
    summary_df = pd.DataFrame(summary_df_dict)
    
    writer = pd.ExcelWriter(validation_file_path, engine="openpyxl", mode="a", if_sheet_exists='replace')
    summary_df.to_excel(writer, index=False, sheet_name=required_sheet_name)
    writer.close()
    del writer



def attachment_queue_writer( 
    dict_: Dict[AnyStr, AnyStr], 
    mop_attachment_task: bool, 
    cr_approval_task: bool,
    logs: list,
    date_: datetime
) -> List[AnyStr]:
    """Drain result queues and persist per-region statuses to Excel and the database.

    Collects ``(cr, result)`` pairs from ``mop_attachment_queue`` (when
    ``mop_attachment_task``) and ``cr_approval_queue`` (when ``cr_approval_task``)
    into one dict, so the last dequeued value for a CR wins. Queued CRs are grouped
    by lower-cased ``cr_to_region_dict[cr]`` (falling back to ``DEFAULT_REGION``,
    ``"all"``, when blank). For each region it resolves the validation workbook
    via ``MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE`` and ``task_date_label(5,
    date_)``, creates parent directories and a workbook/sheet if missing, and calls
    ``mop_attachment_and_cr_approval_sheet_maker`` only when the sheet is absent.

    Each CR in the region group is added or updated via ``ExcelModifier`` in
    ``MOP Attachment Status`` (when ``mop_attachment_task``) or ``CR Approval
    Status`` (when ``cr_approval_task``; this column wins when both flags are True).
    Values whose stripped lower-case text is in ``wrong_value_list``
    (``"faliure"``, ``"not approved"``, ``"tempna"``, ``"none"``, ``"na"``,
    ``"n/a"``, ``""``) set ``CRWiseStatus.MOP_Attachment`` or ``CR_Approval`` to
    ``"Failed"`` (otherwise ``"Success"``) under ``select_for_update`` in a
    ``default`` DB transaction, and fill the status and ``CR No`` cells red
    (``FF5050``). ``normal_styler()`` styles and saves each workbook. When no
    items are queued, ``regions_to_crs`` is empty and no files are touched.

    Args:
        dict_: Mapping used only to build existing-CR metadata / seed values.
        mop_attachment_task: Drain MOP queue and update MOP status column/field.
        cr_approval_task: Drain approval queue and update approval column/field.
        logs: Log list appended in place with one message per updated workbook.
        date_: Night date used to build the date folder label.

    Returns:
        List[AnyStr]: The same ``logs`` list (possibly with string entries appended;
        note other helpers append tuples to logs).

    Raises:
        CRWiseStatus.DoesNotExist: If a queued CR has no active ``CRWiseStatus`` row.
        OSError: If validation workbooks cannot be created, locked or saved.
    """
    required_sheetname = "MOP Attachment and CR Approval"
    red_color = "FF5050"
    # Legacy list includes the misspelling "faliure"; matched after strip().lower().
    wrong_value_list = ["faliure", "not approved", "tempna", "none", "na", "n/a", ""]
    
    # Drain selected queues; the last dequeued entry for a CR overwrites earlier ones.
    items_dict = {}
    
    if mop_attachment_task:
        while not mop_attachment_queue.empty():
            item = mop_attachment_queue.get()
            items_dict[item[0]] = item[1]
    
    if cr_approval_task:
        while not cr_approval_queue.empty():
            item = cr_approval_queue.get()
            items_dict[item[0]] = item[1]
    
    crs_in_queue = list(items_dict.keys())
    
    # One status file per region: each file holds only that region's CRs.
    regions_to_crs: Dict[str, List[str]] = defaultdict(list)
    for cr in crs_in_queue:
        region = (
            str(cr_to_region_dict.get(cr) or "").strip().lower() or DEFAULT_REGION
        )
        regions_to_crs[region].append(cr)
    
    for region, crs_in_region in regions_to_crs.items():
        validation_file_path = str(
            format_env_path(
                "MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE",
                task_date_label(5, date_),
                region,
            )
        )

        os.makedirs(
            os.path.dirname(validation_file_path),
            exist_ok=True
        )

        if not os.path.exists(validation_file_path):
            from openpyxl import Workbook
            wb = Workbook()
            ws = wb.active
            ws.title = required_sheetname
            wb.save(validation_file_path)
            wb.close()
            del wb

        sheet_names = []
        excel_file = pd.ExcelFile(validation_file_path, engine="openpyxl")
        # validation_summary_df = pd.read_excel(excel_file, sheet_name="Summary")
        sheet_names = excel_file.sheet_names
        excel_file.close()
        del excel_file
        
        if required_sheetname not in sheet_names:
            region_dict = {
                cr: dict_.get(cr, "")
                for cr in crs_in_region
            }
            mop_attachment_and_cr_approval_sheet_maker(
                validation_file_path, required_sheetname, region_dict
            )
        
        # CRs already present in this region's sheet.
        crs = [
            cr for cr in list(dict_.keys())
            if (str(cr_to_region_dict.get(cr) or "").strip().lower() or DEFAULT_REGION) == region
        ]
        
        # print(f"{crs = }")
        excel_modifier_obj = ExcelModifier(validation_file_path, required_sheetname)
        
        i = 0
        while i < len(crs_in_region):
            cr = crs_in_region[i]
            row_index = None
            # print(f"{cr = }")
            dimension = excel_modifier_obj.worksheet.calculate_dimension()
            
            # Fresh/empty sheet: bootstrap metadata cells before setting the status.
            if dimension == 'A1:A1':
                excel_modifier_obj.value_adder("CR No", value=cr, row=row_index)
                row_index = excel_modifier_obj.get_row_based_on_value("CR No", cr)
                excel_modifier_obj.value_adder("Risk", value=cr_to_risk_dict.get(cr, ""), row=row_index)
                excel_modifier_obj.value_adder("Region", value=cr_to_region_dict.get(cr, ""), row=row_index)
                excel_modifier_obj.value_adder("Circle", value=cr_to_circle_dict.get(cr, ""), row=row_index)
                excel_modifier_obj.value_adder("Activity Description", value=cr_to_activity_description_dict.get(cr, ""), row=row_index)
            
            column_name = ""
            if mop_attachment_task:
                    # validation_summary_df.loc[validation_summary_df["CR No"].astype(str) == cr, validation_summary_df.columns.get_loc("MOP Attachment Status")] = items_dict[cr]
                    column_name = "MOP Attachment Status"
            
            if cr_approval_task:
                # validation_summary_df.loc[validation_summary_df["CR No"].astype(str) == cr, validation_summary_df.columns.get_loc("CR Approval Status")] = items_dict[cr]
                column_name = "CR Approval Status"
            

            if cr not in crs:
                # validation_summary_df.iloc[len(crs)+i, validation_summary_df.columns.get_loc("CR No")].value = cr
                excel_modifier_obj.value_adder("CR No", value=cr)

                # print(f"CR {cr} not found in validation summary\n",excel_modifier_obj.to_markdown())
                # if mop_attachment_task:
                #     # print(f"MOP Attachment Status for CR {cr}\n",validation_summary_df.iloc[len(crs) + i, validation_summary_df.columns.get_loc("MOP Attachment Status")])
                #     # validation_summary_df.iloc[len(crs) + i, validation_summary_df.columns.get_loc("MOP Attachment Status")].value = items_dict[cr]
                #     column_name = "MOP Attachment Status"
                # if cr_approval_task:
                #     # print(f"CR Approval Status for CR {cr}\n",validation_summary_df.iloc[len(crs) + i, validation_summary_df.columns.get_loc("CR Approval Status")])
                #     # validation_summary_df.iloc[len(crs) + i, validation_summary_df.columns.get_loc("CR Approval Status")].value = items_dict[cr]
                #     column_name = "CR Approval Status"
            if row_index is not None:
                row_index = excel_modifier_obj.get_row_based_on_value("CR No", cr)

            if cr not in crs:
                excel_modifier_obj.value_adder("Risk", value=cr_to_risk_dict.get(cr, ""), row=row_index)
                excel_modifier_obj.value_adder("Region", value=cr_to_region_dict.get(cr, ""), row=row_index)
                excel_modifier_obj.value_adder("Circle", value=cr_to_circle_dict.get(cr, ""), row=row_index)
                excel_modifier_obj.value_adder("Activity Description", value=cr_to_activity_description_dict.get(cr, ""), row=row_index)
            excel_modifier_obj.value_adder(column_name, value=items_dict[cr], row=row_index)


            # Lock the active CRWiseStatus row so concurrent status writers do not race.
            with transaction.atomic(using='default'):
                cr_row = CRWiseStatus.objects.using('default').select_for_update().get(cr_no=cr, is_active=True)
                value = str(items_dict[cr]).strip().lower()
                if mop_attachment_task:
                    if value in wrong_value_list:
                        cr_row.MOP_Attachment = _make_serializable("Failed")
                    else:
                        cr_row.MOP_Attachment = _make_serializable("Success")

                elif cr_approval_task:
                    if value in wrong_value_list:
                        cr_row.CR_Approval = _make_serializable("Failed")
                    else:
                        cr_row.CR_Approval = _make_serializable("Success")

                cr_row.save()
                # transaction.on_commit(lambda: sync_replica_task(), using='default')

            if str(items_dict[cr]).strip().lower() in wrong_value_list:
                excel_modifier_obj.colorizer_based_on_value_and_header(header=column_name, value=items_dict[cr], color=red_color)
                excel_modifier_obj.colorizer_based_on_value_and_header(header="CR No", value=cr, color=red_color)

            i += 1
        
        # print(excel_modifier_obj.to_markdown())
        
        excel_modifier_obj.normal_styler()
        logs.append(
            f"Validation file {os.path.basename(validation_file_path)} updated successfully"
        )
    return logs


def blank_error_protocol_db_updater(list_of_crs: List[AnyStr]):
    """Mark active ``CRWiseStatus`` rows as ``Failed`` for invalid-protocol CRs.

    Runs inside one ``transaction.atomic(using="default")`` block, locking each
    active ``CRWiseStatus`` row with ``select_for_update`` and setting its general
    ``status`` column (not ``MOP_Attachment``) to ``"Failed"``. Replica sync hook
    is commented out.

    Args:
        list_of_crs: CR numbers (``cr_no`` values) to mark as Failed.

    Returns:
        None.

    Raises:
        CRWiseStatus.DoesNotExist: Rolls back the whole transaction when raised.
    """
    with transaction.atomic(using='default'):
        for cr in list_of_crs:
            cr_row = CRWiseStatus.objects.using('default').select_for_update().get(cr_no=cr, is_active=True)
            cr_row.status = _make_serializable("Failed")
            cr_row.save()
        # transaction.on_commit(lambda: sync_replica_task(), using='default')


def planning_cr_mop_attachment_dict_maker(
    mop_attachment_dict: Dict[AnyStr, AnyStr], planning_sheet_df: pd.DataFrame
) -> Dict[AnyStr, AnyStr]:
    """Build a CR-to-MOP-notes mapping from planning ``Protocol`` values.

    For each unique ``CR No`` in ``planning_sheet_df`` (compared as strings,
    though row selection compares ``planning_sheet_df["CR No"]`` against the
    string value), gathers comma-separated ``Protocol`` tokens lower-cased and
    stripped across all rows for that CR, de-duplicates them with ``set`` (so
    ordering is not stable), keeps tokens present as keys of
    ``mop_attachment_dict`` and joins their MOP links with newlines after the
    prefix ``"MOP Links:\n"`` (prefix alone when no protocol matches).

    Args:
        mop_attachment_dict: Mapping of lower-cased protocol name to MOP link.
        planning_sheet_df: Planning rows containing ``CR No`` and ``Protocol``.

    Returns:
        Dict[AnyStr, AnyStr]: ``CR No`` (string) -> ``"MOP Links:\n..."`` text used
        as the ITSM MOP notes field.

    Raises:
        KeyError: If ``CR No`` or ``Protocol`` columns are absent.
    """
    result_dict = {}
    Planning_sheet_protocol_column_name = "Protocol"
    unique_crs_in_planning_sheet = planning_sheet_df['CR No'].astype(str).str.strip().unique()
    
    i = 0
    while i < unique_crs_in_planning_sheet.size:
        selected_cr = unique_crs_in_planning_sheet[i]
        temporary_dataframe = planning_sheet_df.loc[planning_sheet_df["CR No"] == selected_cr]
        mop_links_to_be_attached: list = []
        if temporary_dataframe.shape[0] > 1:
            j = 0
            while j < temporary_dataframe.shape[0]:
                protocols = (
                    str(temporary_dataframe.iloc[j][Planning_sheet_protocol_column_name]).strip().split(",")
                )
                protocols = [
                    str(protocol).strip().lower()
                    for protocol in protocols
                    if str(protocol).strip().lower() != "TempNA"
                ]
                # set() de-duplicates protocols, so the joined MOP link order is not stable.
                protocols = list(set(protocols))
                mop_links_to_be_attached.extend(protocols)
                mop_links_to_be_attached = list(set(mop_links_to_be_attached))
                j += 1

        if temporary_dataframe.shape[0] == 1:
            protocols = str(temporary_dataframe.iloc[0][Planning_sheet_protocol_column_name]).strip().split(",")
            protocols = [str(protocol).strip().lower() for protocol in protocols]
            protocols = list(set(protocols))
            mop_links_to_be_attached.extend(protocols)
            mop_links_to_be_attached = list(set(mop_links_to_be_attached))

        temp_string_to_fill = "MOP Links:\n"

        temp_string_to_fill = temp_string_to_fill + "\n".join(
            [
                str(mop_attachment_dict[mop_link.lower()])
                for mop_link in [
                    str(protocol)
                    for protocol in mop_links_to_be_attached
                    if protocol in mop_attachment_dict.keys()
                ]
            ]
        )
        result_dict[selected_cr] = temp_string_to_fill
        i += 1

    return result_dict


def cr_protocol_to_mop_attachment_dict_maker(logs: List[AnyStr]) -> Tuple[Dict[AnyStr, AnyStr], pd.DataFrame, List[AnyStr]]:
    """Load Protocol-to-MOP-link mappings from the MOP inventory workbook.

    Reads the workbook at ``os.getenv("MOP_ATTACHMENT_INVENTORY_SHEET")`` only
    when the path exists and ends with ``.xlsx``, ``.xls`` or ``.xlsm`` (opened
    with ``engine="openpyxl"``). From sheet ``MOP_Link`` it replaces NaN with
    ``"TempNA"`` and drops rows whose ``Protocol`` is ``""`` or ``"TempNA"``
    (after stripping; case-sensitive comparison). Remaining rows map stripped
    lower-cased ``Protocol`` to stripped ``MOP Link``; later duplicate protocols
    overwrite earlier ones.

    Args:
        logs: Log list appended in place (timestamped tuples for read start/errors).

    Returns:
        Tuple[dict, pd.DataFrame, list]: ``(protocol_to_link, inventory_df, logs)``.

    Raises:
        Exception: Read/parse errors from openpyxl/pandas are logged and re-raised.
        UnboundLocalError: When the inventory file is missing or does not have one
            of the accepted extensions, ``inventory_sheet_df`` is never bound and
            the return statement raises ``UnboundLocalError``.
    """
    result = {}

    sheet_name = "MOP_Link"
    Mop_column_name = "MOP Link"
    Protocol_column_name = "Protocol"
    
    inventory_workbook_name = os.getenv("MOP_ATTACHMENT_INVENTORY_SHEET")

    if os.path.exists(inventory_workbook_name) and inventory_workbook_name.endswith(
        (".xlsx", ".xls", ".xlsm")
    ):
        # Code for reading the excel file containing inventory database
        logs.append(
            (    
                _timestamp(),
                f"\nReading the excel file containing inventory database: {os.path.basename(inventory_workbook_name)}\n",
            )
        )

        excel_file = pd.ExcelFile(inventory_workbook_name, engine="openpyxl")
        try:
            inventory_sheet_df = pd.read_excel(excel_file, sheet_name=sheet_name)
            # Normalise blanks to TempNA so blank protocol rows drop out in the filter below.
            inventory_sheet_df = inventory_sheet_df.where(
                ~pd.isna(inventory_sheet_df), "TempNA"
            )
            inventory_sheet_df = inventory_sheet_df.loc[
                ~inventory_sheet_df[Protocol_column_name].astype(str).str.strip().isin(["", "TempNA"])
                ]
        except Exception as e:
            logs.append(
                (    
                    _timestamp(),
                    f"\nException Occured ({e.__class__.__name__})\n",
                    f"{traceback.format_exc()}\n{e}",
                )
            )
            raise e
        
        excel_file.close()
        del excel_file
        
        if not inventory_sheet_df.empty:
            result = dict(
                zip(
                    inventory_sheet_df[Protocol_column_name].astype(str).str.strip().str.lower(),
                    inventory_sheet_df[Mop_column_name].astype(str).str.strip()
                )
            )

    return result, inventory_sheet_df, logs


def crs_with_blank_or_wrong_protocols_finder(
    inventory_sheet_df: pd.DataFrame, 
    df: pd.DataFrame,
    logs: List[AnyStr]
) -> Tuple[List[AnyStr], bool, List[AnyStr]]:
    """Validate CR protocols against the inventory and compute the MOP run gate.

    Builds lower-cased ``Protocol`` tokens per unique non-null CR from ``df``
    (splits comma-separated values) and flags tokens not in the unique lower-cased
    ``inventory_sheet_df`` protocols. ``tempna`` mismatches are relabelled
    ``"Blank Entry"`` and error lists per CR are de-duplicated. Three outcomes:

    * No errors: logs and returns ``([], True, logs)``.
    * Only ``Blank Entry`` errors (all CRs with errors): marks ``Planning Status
      == "planned"`` error CRs as ``CRWiseStatus.status = "Failed"`` via a joined
      thread, returns ``(all_error_crs, True, logs)`` so ``mop_attachment_func``
      excludes them and still processes the remaining CRs.
    * Any non-blank error (or mixed error types): marks every error CR's
      ``CRWiseStatus.status`` as ``"Failed"`` via a joined thread, logs the error
      details, and returns ``([], False, logs)`` (``result_list`` stays empty and
      ``False`` blocks MOP attachment for the run).

    Thread exceptions inside ``blank_error_protocol_db_updater`` are not
    re-raised in the calling thread.

    Args:
        inventory_sheet_df: DataFrame whose ``Protocol`` column lists valid entries.
        df: Full planning DataFrame with ``CR No``, ``Protocol``, ``Planning Status``.
        logs: Log list appended in place with strings or message tuples.

    Returns:
        Tuple[list, bool, list]: ``(cr_numbers_to_skip, proceed_flag, logs)``.

    Raises:
        KeyError: If required DataFrame columns are missing.
    """
    result_list = []
    temp_flag = False
    
    Protocol_column_name = "Protocol"
    # Mop_column_name = "MOP_Link"
    Planning_sheet_protocol_column_name = "Protocol"
    
    # Getting the array of all the mentioned protocols in the inventory sheet
    unique_acceptable_protocols_from_mop_links = inventory_sheet_df[
        Protocol_column_name
    ].astype(str).str.strip().str.lower().unique()
    
    cr_to_protocol_mapping: dict = {}
    unique_crs_in_planning_sheet = (
        df["CR No"].dropna().unique().astype(str)
    )

    logs.append("Finding CRs with blank or wrong protocols...")
    i = 0
    while i < unique_crs_in_planning_sheet.size:
        selected_cr = unique_crs_in_planning_sheet[i]
        cr_protocols: list = []
        temp_df = df.loc[df["CR No"] == selected_cr]
        if temp_df.shape[0] > 0:
            j = 0
            while j < temp_df.shape[0]:
                protocols = str(temp_df.iloc[j][Planning_sheet_protocol_column_name]).strip().lower()
                if protocols != "TempNA":
                    cr_protocols.extend(protocols.split(","))
                else:
                    cr_protocols.append(protocols)
                j += 1

            cr_to_protocol_mapping[selected_cr] = cr_protocols
        i += 1

    unique_crs_in_cr_to_protocol_mapping = list(cr_to_protocol_mapping.keys())
    # print(f"{unique_crs_in_cr_to_protocol_mapping = }")

    error_dictionary: dict = {}

    # print(f"{unique_crs_in_cr_to_protocol_mapping = }")
    i = 0
    while i < len(unique_crs_in_cr_to_protocol_mapping):
        selected_cr = unique_crs_in_cr_to_protocol_mapping[i]
        protocols = cr_to_protocol_mapping[selected_cr]
        j = 0
        while j < len(protocols):
            protocol = str(protocols[j]).strip()
            if protocol not in unique_acceptable_protocols_from_mop_links:
                if (protocol == "TempNA") or (protocol == "tempna"):
                    protocol = "Blank Entry"
                if selected_cr not in error_dictionary.keys():
                    error_dictionary[selected_cr] = [protocol]
                else:
                    error_dictionary[selected_cr].append(protocol)

                error_dictionary[selected_cr] = list(
                    set(error_dictionary[selected_cr])
                )

            j += 1
        i += 1
    unique_error_protocols_in_error_dictionary = []
    if len(error_dictionary) > 0:
        unique_error_protocols_in_error_dictionary = list(
            set(
                [
                    str(error_protocol).lower().strip()
                    for error_cr in error_dictionary.keys()
                    for error_protocol in error_dictionary[error_cr]
                ]
            )
        )
        
    if len(unique_error_protocols_in_error_dictionary) > 0:
        if len(unique_error_protocols_in_error_dictionary) == 1:
            if (
                unique_error_protocols_in_error_dictionary[0]
                == "blank entry"
            ):
                planned_crs_with_blank_protocols = []
                # unplanned_crs_with_blank_protocols = []
                error_dictionary_crs = list(error_dictionary.keys())
                planned_crs = (
                    df.loc[
                        df["Planning Status"].astype(str).str.strip().str.lower().isin(['planned'])
                    ]["CR No"]
                    .astype(str)
                    .unique()
                )

                if len(planned_crs) > 0:
                    p = 0
                    while p < len(error_dictionary_crs):
                        if error_dictionary_crs[p] in planned_crs:
                            planned_crs_with_blank_protocols.append(
                                error_dictionary_crs[p]
                            )
                        # else:
                        #     unplanned_crs_with_blank_protocols.append(
                        #         error_dictionary_crs[p]
                        #     )
                        p += 1
                
                if (
                    len(planned_crs_with_blank_protocols) > 0
                ):
                    logs.append(
                        f"CRs with blank entry in protocols: \n{'\n\t'.join(planned_crs_with_blank_protocols)}"
                    )

                    # Run DB updates in a joined thread; exceptions inside it do not propagate here.
                    thread = Thread(target=blank_error_protocol_db_updater, args=(planned_crs_with_blank_protocols,),)

                    thread.start()
                    thread.join()
                
                temp_flag = True
                result_list = list(error_dictionary.keys())
                
            else:
                logs.append(
                    (
                        "Errors in Protocols Entries found:\n\n",
                        "\n".join(
                            [
                                f"{cr} : {', '.join(protocols)}"
                                for cr, protocols in error_dictionary.items()
                            ]
                        )
                    )
                )
                thread = Thread(target=blank_error_protocol_db_updater, args=(list(error_dictionary.keys()),),)
                thread.start()
                thread.join()
                temp_flag = False
                
        else:
            logs.append(
                (
                    "Errors in Protocols Entries found:\n\n",
                    "\n".join(
                        [
                            f"{cr} : {', '.join(protocols)}"
                            for cr, protocols in error_dictionary.items()
                        ]
                    )
                )
            )

            thread = Thread(target=blank_error_protocol_db_updater, args=(list(error_dictionary.keys()),),)
            thread.start()
            thread.join()
            temp_flag = False
    
    else:
        logs.append("No errors in Protocols Entries found.")
        # print(temp_flag)
        temp_flag = True
    
    return result_list, temp_flag, logs


def thread_task(
    cr_batch: List[AnyStr],
    cr_approval: bool,
    mop_attachment_string_dict: Optional[Dict[AnyStr, AnyStr]] = None,
    username: str = "",
    session_file: Optional[str] = None,
):
    """Worker: attach MOP links or approve a batch of CRs in ITSM with Playwright.

    Launches headed Chromium (``headless=False``) using ``pcm.get_browser()`` and
    opens a context from ``session_file`` (or ``ITSM_SESSION_FILE`` env var) and a
    page via ``pcm.new_page_opener``. Iterates ``cr_batch``:

    * ``cr_approval=True``: calls ``pcm.cr_approval_func(cr, page, username)`` and
      puts ``(cr, result)`` on ``cr_approval_queue``.
    * ``cr_approval=False``: calls ``pcm.mop_attachment_func(cr,
      mop_attachment_string_dict[cr], page, True)`` (locking enabled) and puts
      ``(cr, result)`` on ``mop_attachment_queue``.

    Exceptions inside the CR loop are caught once for the batch, appended to local
    ``logs`` and not re-raised, so remaining CRs in the batch are skipped.
    ``finally`` forwards serializable ``logs`` entries to ``glogs`` (when set),
    closes page/context/browser, stops Playwright (also managed by the ``with``
    block) and sets the local ``stop_event`` (not shared with callers).

    Args:
        cr_batch: CR numbers assigned to this worker.
        cr_approval: True for CR approval, False for MOP link attachment.
        mop_attachment_string_dict: CR -> MOP notes text (required when False).
        username: Lower-case employee signum used by ``pcm.cr_approval_func``.
        session_file: Browser storage-state JSON path.

    Returns:
        None: Per-CR outcomes are delivered through the module-level queues.

    Raises:
        Exception: Browser launch or page-opening failures before the ``try``
            block propagate to the submitting future.
    """
    global glogs
    stop_event = Event()
    logs = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=False,
            executable_path=pcm.get_browser(),
            timeout=15000,
        )
        context = browser.new_context(
            storage_state=session_file or os.getenv("ITSM_SESSION_FILE")
        )
        page, logs = pcm.new_page_opener(context, logs)

        try:
            pass
            i = 0
            while i < len(cr_batch):
                cr = cr_batch[i]

                message_string = (
                    f"Attaching MOP Link for CR : {cr}..."
                    if not cr_approval
                    else f"Approving CR : {cr}..."
                )

                # Process the current CR here
                if logs:
                    logs.append(_make_serializable(message_string))

                match cr_approval:
                    case True:
                        cr_approval_queue.put(
                            (cr, pcm.cr_approval_func(cr, page, username))
                        )
                    case False:
                        mop_attachment_queue.put(
                            (cr, pcm.mop_attachment_func(cr, mop_attachment_string_dict[cr], page, True))
                        )
                i += 1

        except Exception as e:
            logs.append(
                    (   
                        _timestamp(),
                        f"Exception occurred ({e.__class__.__name__})!!",
                        f"{traceback.format_exc()}\n\n{e}",)
                )

        finally:
            if glogs:
                for elem in logs:
                    glogs.put(_make_serializable(elem))
            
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


def mop_attachment_func(
    df: pd.DataFrame,
    task:dict,
    runtime: dict,
    timestamp_fn: Callable,
    user_email: str, 
    logs: List[AnyStr],
    date_: datetime,
    username: str = "",
) -> List[AnyStr]:
    """Run the MOP attachment stage over a planning DataFrame.

    Copies ``df`` and drops rows where ``CR No`` or ``Protocol`` equals
    ``"TempNA"`` (case-sensitive), loads ``(mop_attachment_dict,
    inventory_sheet_df)`` from ``cr_protocol_to_mop_attachment_dict_maker`` and
    runs ``crs_with_blank_or_wrong_protocols_finder`` on the full copy. Only when
    its gate flag is True does it exclude CRs returned in
    ``crs_with_blank_protocols``, build ``planning_cr_mop_attachment_dict`` and
    split ``unique_crs_in_planning_sheet`` into batches of 10 with
    ``bm.main_method``. If batching succeeds it obtains an ITSM session by looping
    ``pcm.session_maker`` until True, submits every batch to a 5-worker
    ``ThreadPoolExecutor`` running ``thread_task`` with ``cr_approval=False``,
    waits on all futures, and calls ``pcm.session_breaker(runtime=runtime)`` to
    log out and delete the session file. Afterwards, when ``mop_attachment_queue``
    is not None, flushes queued results through ``attachment_queue_writer`` with
    ``(mop_attachment_task=True, cr_approval_task=False)``.

    Body exceptions (including the inventory ``UnboundLocalError`` and worker
    ``future.result()`` errors) are caught and appended to ``logs``; ``finally``
    drains remaining items from ``glogs`` into ``logs``.

    Args:
        df: Planning DataFrame (already filtered to planned, region-selected CRs).
        task: Task dict passed to ``pcm.session_maker``.
        runtime: Runtime dict for login handshakes and session file paths.
        timestamp_fn: Timestamp callable forwarded to ``session_maker``.
        user_email: User email forwarded to ``session_maker``.
        logs: Log list extended and returned.
        date_: Night date used for status workbook paths.
        username: Lower-case employee signum (unused in MOP branch of worker).

    Returns:
        List[AnyStr]: The ``logs`` list (may contain strings and tuples).
    """
    global mop_attachment_queue
    try:
        full_df = df.copy(deep=True)
        Planning_sheet_protocol_column_name = "Protocol"
        
        df = df.loc[(df["CR No"] != "TempNA") & (df[Planning_sheet_protocol_column_name] != "TempNA")]

        unique_crs_in_planning_sheet = df["CR No"].unique().astype(str)

        mop_attachment_dict, inventory_sheet_df, logs = cr_protocol_to_mop_attachment_dict_maker(logs)

        crs_with_blank_protocols, token_for_mop_attachment_trigger, logs = crs_with_blank_or_wrong_protocols_finder(inventory_sheet_df, full_df, logs)

        if token_for_mop_attachment_trigger:
            if len(crs_with_blank_protocols) > 0:
                unique_crs_in_planning_sheet = np.setdiff1d(
                    unique_crs_in_planning_sheet, np.array(crs_with_blank_protocols)
                )
                df = df.loc[
                    df["CR No"].astype(str).str.strip().isin(unique_crs_in_planning_sheet)
                ]

            planning_cr_mop_attachment_dict = planning_cr_mop_attachment_dict_maker(
                mop_attachment_dict, df
            )
            
            if unique_crs_in_planning_sheet.size > 0:
                batch_creation_success, batches, logs = bm.main_method(
                    unique_crs_in_planning_sheet.tolist(), logs
                )
                
                if batch_creation_success:
                    session_created = None
                    session_file = pcm.get_itsm_session_file_path(runtime)
                    # print(batches)

                    # Block until ITSM login (password/OTP via runtime events) yields a session.
                    while not session_created:
                        session_created, logs = pcm.session_maker(
                            logs,
                            task,
                            False,
                            runtime,
                            timestamp_fn,
                            user_email
                        )
                    
                    with ThreadPoolExecutor(max_workers=5) as executor:
                        futures = [
                            executor.submit(
                                thread_task,
                                batch,
                                False,
                                planning_cr_mop_attachment_dict,
                                username,
                                session_file,
                            )
                            for batch in batches
                        ]

                    for future in futures:
                        future.result()
                    
                    pcm.session_breaker(runtime=runtime)
        
                # Queue instances are always truthy; this checks that run_task initialised it.
                if mop_attachment_queue:
                    logs = attachment_queue_writer(planning_cr_mop_attachment_dict, True, False, logs, date_)
    
    except Exception as e:
        logs.append((
            "Error in mop_attachment_func",
            traceback.format_exc()
        ))
    
    finally:
        if glogs:
            while not glogs.empty():
                logs.append(glogs.get())
    
    return logs


def cr_approval_func(
    df: pd.DataFrame,
    task:dict,
    runtime: dict,
    timestamp_fn: Callable,
    user_email: str, 
    logs: List[AnyStr],
    date_: datetime,
    username:str=""
) -> List[AnyStr]:
    """Run the ITSM CR approval stage (helper not currently called by ``run_task``).

    Builds a local ``cr_approval_task_status_dict`` labelling rows whose
    ``Planning Status`` is not exactly ``"Planned"`` as ``"CR is not in Planned
    State"`` (never persisted or returned). Filters ``df`` to ``CR No !=
    "TempNA"``, ``Planning Status`` equal to ``"planned"`` case-insensitively, and
    ``len(CR No) > 10`` (a length heuristic to skip short/FNI-style identifiers).
    When rows remain, loops ``pcm.session_maker`` until an ITSM session is
    created, batches CRs via ``bm.main_method`` (size 10), runs up to 5
    ``thread_task`` workers with ``cr_approval=True`` and
    ``pcm.cr_approval_func`` on the page, breaks the ITSM session via
    ``pcm.session_breaker`` and writes ``cr_approval_queue`` results with
    ``attachment_queue_writer(..., False, True, ...)`` (which updates
    ``CRWiseStatus.CR_Approval``). Exceptions are caught and appended to ``logs``;
    ``finally`` drains ``glogs`` into ``logs``.

    Args:
        df: Planning DataFrame with ``CR No`` and ``Planning Status``.
        task: Task dict for ``pcm.session_maker``.
        runtime: Runtime dict for login handshakes and session files.
        timestamp_fn: Timestamp callable forwarded to ``session_maker``.
        user_email: User email forwarded to ``session_maker``.
        logs: Log list extended and returned.
        date_: Night date for status workbook paths.
        username: Employee signum passed to ``pcm.cr_approval_func`` in workers.

    Returns:
        List[AnyStr]: The ``logs`` list (strings and tuples).
    """
    try:
        cr_approval_task_status_dict = {}
        df_for_blank_or_discussed_or_swapped = df.loc[
            (df["CR No"] != "TempNA") & (df["Planning Status"] != "Planned")
        ]

        if df_for_blank_or_discussed_or_swapped.shape[0] > 0:
            i = 0
            while i < df_for_blank_or_discussed_or_swapped.shape[0]:
                cr = df_for_blank_or_discussed_or_swapped.iloc[i]["CR No"]
                cr_approval_task_status_dict[cr] = "CR is not in Planned State"
                i += 1

        df = df.loc[(df["CR No"] != "TempNA") & (df["Planning Status"].astype(str).str.lower().isin(['planned']))]
        planned_df_dict = dict(
            zip(
                df["CR No"].astype(str).str.strip(),
                df["Planning Status"].astype(str).str.strip()
            )
        )

        # df = df.loc[~df["CR No"].astype(str).str.upper().str.contains("FNI")]
        df = df.loc[df["CR No"].astype(str).str.upper().map(len) > 10]
        if df.shape[0] > 0:
            session_created = None
            session_file = pcm.get_itsm_session_file_path(runtime)

            while not session_created:
                session_created, logs = pcm.session_maker(
                    logs,
                    task,
                    False,
                    runtime,
                    timestamp_fn,
                    user_email
                )
                
            batch_creation_success, batches, logs = bm.main_method(df['CR No'].astype(str).str.strip().unique().tolist(), logs)
            if batch_creation_success:
                with ThreadPoolExecutor(max_workers=5) as executor:
                    futures = [
                        executor.submit(
                            thread_task, batch, True, None, username, session_file
                        )
                        for batch in batches
                    ]

                    for future in futures:
                        future.result()
            pcm.session_breaker(runtime=runtime)
            
            if cr_approval_queue:
                logs = attachment_queue_writer(planned_df_dict, False, True, logs, date_)
   
    except Exception as e:
        logs.append((
                f"  Exception Occurred: {str(e.__class__.__name__)}",
                f"{traceback.format_exc()}\n\n{e}",
            ))
    
    finally:
        if glogs:
            while not glogs.empty():
                logs.append(glogs.get())
    return logs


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
    """Entry point for task 5 (``MOP Attachment & Approvals``) used by ``start_task``.

    Full flow:
        1. Initialises fresh module-level ``glogs``, ``cr_approval_queue`` and
           ``mop_attachment_queue`` ``Queue`` instances (isolated per run because
           the runner executes a fresh module copy), defaults ``GLOBAL_LOGS`` and
           ``timestamp_fn``, sets ``runtime["status"] = "Running"`` and
           ``download_ready = False``, and clears password/OTP values without
           replacing the ``Event`` objects created by ``make_runtime()``.
        2. Parses ``selected_date`` with ``dp.parse`` (night date). Ensures an
           ``MOP Attachment and CR Approval`` workbook exists for each key in
           ``selected_region_names(regions)`` (or ``["all"]`` when that list is
           empty) at ``MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE`` with
           ``task_date_label(5, date_)`` (``%d-%b-%y``).
        3. Reads active ``SelectedDateTable`` rows for ``execution_date =
           parsed_date + 1 day`` into a planning DataFrame. If none exist, deletes
           ALL ``SelectedDateTable`` rows and bulk-creates active
           ``MasterCRDatabase`` rows for that execution date inside one
           transaction; returns HTTP 400 ``JsonResponse`` if master is empty.
        4. Keeps only CRs whose ``CRWiseStatus.Install_Test_Plan_Downloads`` is not
           ``"success"``, ``Planning Status == "planned"`` and non-blank/non-TempNA
           CR numbers; filters to ``selected_region_keys`` when non-empty.
        5. When rows remain, populates ``cr_to_circle_dict``, ``cr_to_risk_dict``,
           ``cr_to_region_dict`` and ``cr_to_activity_description_dict``, looks up
           the lower-case ``employee_signum`` for ``user_email`` in
           ``UserManagement`` and runs ``mop_attachment_func``. When no rows
           remain, the browser/DB stage is skipped and the function still returns
           ``Completed`` with ``download_ready=True``. ``cr_approval_func`` is
           commented out and not invoked.

    Playwright / ITSM usage:
        Performed inside ``mop_attachment_func`` / ``thread_task``: interactive ITSM
        login via ``pcm.session_maker`` (password/OTP through ``runtime`` events),
        storage state saved to ``pcm.get_itsm_session_file_path(runtime)``, up to 5
        headed Chromium workers opening pages via ``pcm.new_page_opener`` and
        calling ``pcm.mop_attachment_func`` per CR, then ITSM logout and session
        file deletion via ``pcm.session_breaker`` (skipped if worker futures raise).

    File writes:
        Per-region ``MOP_Attachment_Approval_status_<region>.xlsx`` workbooks
        (sheet ``MOP Attachment and CR Approval``) are created if absent and
        updated via ``ExcelModifier``. Download name returned points only to the
        ``primary_region(regions)`` workbook (``region_paths`` returns it unchanged
        for task 5 because tasks 2-5 write per-region outputs natively).

    Runtime status values:
        Sets ``runtime["status"]`` to ``"Running"`` and never writes a terminal
        status itself. ``views.start_task``'s ``_runner`` sets final
        ``runtime["status"]`` from the returned dict's ``"status"``
        (``"Completed"``), sets ``"Completed"`` with ``download_ready=False`` for a
        non-dict return (the HTTP 400 ``JsonResponse`` early return), and sets
        ``"Failed"`` when an exception escapes.

    Args:
        request: Django request (accepted for runner signature; unused here).
        task: Task dict containing ``name`` (and passed to ``session_maker``).
        runtime: Mutable per-run runtime dictionary.
        GLOBAL_LOGS: Log list appended in place (new list when falsy).
        timestamp_fn: Optional timestamp callable (defaults to ``_timestamp``).
        selected_date: Night date string parseable by ``dateutil.parser.parse``.
        user_email: Email used to find ``UserManagement.employee_signum``.
        user_name: Unused (accepted for runner signature compatibility).
        regions: Selected region names/keys (``None`` defaults internal filter list
            to NORTH/SOUTH/EAST/WEST and leaves ``selected_region_keys`` empty).

    Returns:
        dict: ``{"status": "Completed", "message": f"{task['name']} completed
            successfully.", "download_ready": True, "download_name": str(primary
            region validation workbook), "counts": {}}`` on normal completion.

        ``django.http.JsonResponse``: HTTP 400 ``{"ok": False, "message": "No CR
            found for the selected date."}`` when no master CRs exist for
            ``selected_date + 1 day``.

    Raises:
        ValueError: If ``selected_date`` is a string ``dateutil`` cannot parse.
        TypeError: If ``selected_date`` is None or an unsupported type.
        UserManagement.DoesNotExist: If no user row matches ``user_email``.
        Exception: Any unexpected error in ``try`` is appended (traceback) to
            ``GLOBAL_LOGS`` and re-raised (``raise e``).
    """
    global glogs
    global cr_approval_queue
    global mop_attachment_queue
    global cr_to_circle_dict
    global cr_to_risk_dict
    global cr_to_region_dict
    global cr_to_activity_description_dict

    glogs = Queue()
    cr_approval_queue = Queue()
    mop_attachment_queue = Queue()
    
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

    
    try:
        parsed_date = dp.parse(selected_date)
        date_ = parsed_date
        region_name = primary_region(regions)
        selected_region_keys = selected_region_names(regions)

        # One status file per selected region, each holding only that region's CRs.
        for region_key in selected_region_keys or [DEFAULT_REGION]:
            validation_file_path = str(
                format_env_path(
                    "MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE",
                    task_date_label(5, date_),
                    region_key,
                )
            )
            os.makedirs(os.path.dirname(validation_file_path), exist_ok=True)
            if not os.path.exists(validation_file_path):
                GLOBAL_LOGS.append("No MOP Attachment and CR Approval file found, Creating one.")
                from openpyxl import Workbook
                wb = Workbook()
                ws = wb.active
                ws.title = "MOP Attachment and CR Approval"
                wb.save(validation_file_path)
                wb.close()
                del wb

        if regions is not None:
            regions = [str(region).upper() for region in regions]

        else:
            regions = ["NORTH", "SOUTH", "EAST", "WEST"]

        selected_data_df = pd.DataFrame()

        selected_date_data = SelectedDateTable.objects.filter(execution_date=parsed_date + timedelta(days=1), is_active=True).values(*settings.SELECTED_DATE_TABLE_FIELDS)
        
        # print(selected_date_data)
        
        if selected_date_data:
            selected_data_df = selected_date_df_maker(selected_date_data)
        
        else:
            # print("Line No. 793")
            # Fallback clears ALL SelectedDateTable rows (every date), then reseeds from master.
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

                with transaction.atomic(using='default'):
                    SelectedDateTable.objects.using('default').bulk_create(model_instances)
                    # transaction.on_commit(lambda: sync_replica_task(), using='default')

                selected_date_data = SelectedDateTable.objects.filter(execution_date=parsed_date + timedelta(days=1), is_active=True).values(*settings.SELECTED_DATE_TABLE_FIELDS)
                # print(f"{selected_date_data = }")
            selected_data_df = selected_date_df_maker(selected_date_data)
        
        # print(selected_data_df.columns)
        
        cr_wise_status_df = cr_wise_status_df_maker(parsed_date)
        # cr_wise_status_df = cr_wise_status_df.where(~pd.notna(cr_wise_status_df["CR_Hygiene_Checks"]), "")
        cr_wise_status_df["Install_Test_Plan_Downloads"].fillna("", inplace=True)
        # Only CRs not marked Success in Install/Test Plan Downloads proceed to MOP attach.
        cr_wise_status_df = cr_wise_status_df.loc[
            cr_wise_status_df["Install_Test_Plan_Downloads"].astype(str).str.lower().str.strip() != 'success'
        ]

        selected_data_df = selected_data_df.loc[
            (
                selected_data_df["Planning Status"].astype(str).str.strip().astype(str).str.lower() == 'planned'
            )
        ]

        to_be_filter_crs = list(cr_wise_status_df["cr_no"].astype(str).str.strip())
        selected_data_df = selected_data_df.loc[
            selected_data_df["CR No"].astype(str).str.strip().isin(to_be_filter_crs)
        ]

        # Only the selected regions participate in this run.
        if selected_region_keys:
            selected_data_df = selected_data_df.loc[
                selected_data_df["Region"]
                .astype(str)
                .str.strip()
                .str.lower()
                .isin(selected_region_keys)
            ]

        planning_sheet_df = selected_data_df
        # Filling NA values with "TempNA"
        planning_sheet_df = planning_sheet_df.where(
            ~pd.isna(planning_sheet_df), "TempNA"
        )

        # removing rows with TempNA CR values
        planning_sheet_df = planning_sheet_df.loc[
            ~(
                (
                    planning_sheet_df["CR No"]
                    .astype(str)
                    .str.lower()
                    .isin(["tempna", "nan", "na"])
                )
                | (planning_sheet_df["CR No"].astype(str).str.strip().map(len) == 0)
            )
        ]
        planning_sheet_df = planning_sheet_df.loc[
            planning_sheet_df["Planning Status"].astype(str).str.strip().str.lower().isin(['planned'])
        ]

        if planning_sheet_df.shape[0] > 0:
            cr_to_circle_dict = dict(
                zip(
                    planning_sheet_df["CR No"].astype(str).str.strip(),
                    planning_sheet_df["Circle"].astype(str).str.strip()
                )
            )
            
            cr_to_risk_dict = dict(
                zip(
                    planning_sheet_df["CR No"].astype(str).str.strip(),
                    planning_sheet_df["Risk"].astype(str).str.strip()
                )
            )
            
            cr_to_region_dict = dict(
                zip(
                    planning_sheet_df["CR No"].astype(str).str.strip(),
                    planning_sheet_df["Region"].astype(str).str.strip()
                )
            )
            
            cr_to_activity_description_dict = dict(
                zip(
                    planning_sheet_df["CR No"].astype(str).str.strip(),
                    planning_sheet_df["Activity Description"].astype(str).str.strip()
                )
            )

            username = str(UserManagement.objects.using('default').get(email=user_email).employee_signum).lower()
            GLOBAL_LOGS = mop_attachment_func(
                planning_sheet_df,
                task,
                runtime,
                timestamp_fn, 
                user_email,
                GLOBAL_LOGS,
                date_,
                username
            )
            # GLOBAL_LOGS = cr_approval_func(
            #     planning_sheet_df,
            #     task,
            #     runtime,
            #     timestamp_fn, 
            #     user_email,
            #     GLOBAL_LOGS,
            #     date_,
            #     username
            # )

    except Exception as e:
        GLOBAL_LOGS.append(
            f"{traceback.format_exc()}\n{e.__class__.__name__}\n{e}"
        )
        raise e
        # return {
        #     "status": "Failed",
        #     "message": f"{task['name']} fail",
        #     "download_ready": False,
        # }
    
    else:
        return {
            "status": "Completed",
            "message": f"{task['name']} completed successfully.",
            "download_ready": True,
            "download_name": str(
                format_env_path(
                    "MOP_ATTACHMENT_CR_APPROVAL_VALIDATION_FILE",
                    task_date_label(5, date_),
                    region_name,
                )
            ),
            "counts": {},
        }

