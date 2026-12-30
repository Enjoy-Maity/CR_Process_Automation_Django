"""Automation Task 4: "CR Hygiene Checks (BPMS)".

Performs CR hygiene validation for planned BPMS CRs against ITSM (BMC Remedy),
the BPMS reference workbook and the planning sheet, persists results to the
database, and writes one BPMS hygiene status workbook per selected region.

Inputs:
    - Database (``default``): active ``SelectedDateTable`` rows for execution
      date ``selected_date + 1`` day (repopulated from active
      ``MasterCRDatabase`` rows when none exist for that date) and
      ``CRWiseStatus`` rows whose ``CR_Hygiene_Checks`` is not ``"Success"``
      (case-insensitive). Filtered to ``Planning Status == "planned"``,
      ``BPMS CR (Yes/No) == "yes"``, selected regions (when given), and the
      pre-check window on ``Scheduled Start Date+`` (strictly between
      ``selected_date`` 21:00 and next day 06:00, via the shared task 2 helper).
    - ITSM via Playwright in two passes sharing one storage-state session:
      - Pass 1: work details table (file counts, notes, technical design
        notes), backout plan and test plan availability/downloads, manual
        technical design attachment name/download, or auto LLD Automation
        task attachment download.
      - Pass 2: relationship nodes (filtered against service-plus list) and
        the CR Tasks tab table.
    - BPMS reference workbook ``BPMS_DB`` (``os.getenv("BPMS_DB")``, sheet
      ``BPMS_DB``) mapping ``ACTIVITY NAME`` to expected ``FOLDER NAME`` (zip
      base name) and comma-separated ``FILE NAME`` entries.
    - Per-region planning workbook ``Standard_Planning_Sheet.xlsx`` (sheet
      ``Planning_Sheet``) under ``PLANNING_SHEET_DOWNLOAD_FOLDER``.

Outputs:
    - Per-region ``BPMS_CR_Hygiene_Checks_<region>.xlsx`` files (sheet
      ``BPMS_CR_Hygiene_Checks``) under ``BPMS_CR_HYGIENE_CHECKS_FILE``
      (folder label ``task_date_label(4, date_)`` = ``dd-Mon-yy``), styled and
      red-highlighted (``FF5050``) on failed checks.
    - Downloaded attachments under each CR's region folder:
      - Backout/test plans: ``<region folder>/<cr>_<circle>/Backout Plans``
        and ``.../Test Plans``.
      - Manual design zip: ``<region folder>/Install_and_Backout_Plan_Files/
        <cr>_<circle>/Manual_Technical_Design/`` (and auto design under
        ``Auto_Technical_Design``).
    - Updated planning workbooks (``Node Details``, ``Impact``, ``Test Cases``
      cells plus styling) and ``default`` DB rows: ``MasterCRDatabase`` and
      ``SelectedDateTable`` detail fields, and ``CRWiseStatus.CR_Hygiene_Checks``
      set to ``"Success"`` per processed row then downgraded to ``"Unsuccess"``
      by the shared ``validation_file_colorizer`` on failed checks.

Side effects:
    - When ``SelectedDateTable`` has no active rows for ``selected_date + 1``
      day, deletes ALL ``SelectedDateTable`` rows and bulk-creates from
      ``MasterCRDatabase``.
    - Launches headed Chromium browsers (up to 5 concurrent batch threads per
      pass), creates/reuses/deletes ITSM session state files, calls
      ``pcm.session_breaker`` to log out (after pass 2 only), and may trigger
      ITSM lock/save modals handled by ``pcm.call_with_modal_ack``.
    - Creates directories, writes/replaces Excel sheets (removes and recreates
      summary workbooks on ``zipfile.BadZipFile``), uses ``file_lock`` around
      planning workbook updates, and relies heavily on module-global queues
      and dictionaries shared with worker threads. The dashboard loads a fresh
      module per run (``load_fresh_module``) so globals start clean per run.
    - Imports ``validation_file_colorizer``, ``file_reader_and_checker``,
      ``cr_details_update_func`` and ``cr_wise_status_modifier_update_func``
      from ``dashboard.task_modules.cr_hygiene_checks.tasks``.
"""

import os
# import regex as re
import traceback
import pandas as pd
import numpy as np
import zipfile
import dateutil.parser as dp
import dashboard.task_modules.dependencies.batch_methods as bm
import dashboard.task_modules.dependencies.playwright_common_methods_ as pcm
from pathlib import Path
import dashboard.task_modules.dependencies.extra_dependencies as ed
from dashboard.task_modules.dependencies.extra_dependencies import (
    workbook_styling, 
    cr_wise_status_df_maker, 
    # sync_replica_task,
    selected_date_df_maker,
    _norm_series
)
from dashboard.task_modules.dependencies.excel_modifier import ExcelModifier
from dashboard.exceptions import CustomException
from playwright.sync_api import sync_playwright, Page
from typing import AnyStr, List, Tuple, Literal, Callable, Optional
from numpy.typing import ArrayLike
from threading import Event
from datetime import datetime, timedelta, date
from queue import Queue
from concurrent.futures import ThreadPoolExecutor
from threading import Thread
from collections import defaultdict
from dashboard.views import _make_serializable, _timestamp
from dashboard.models import MasterCRDatabase, SelectedDateTable, CRWiseStatus
from django.http import JsonResponse
from django.conf import settings
from django.db import transaction
from dashboard.task_modules.cr_hygiene_checks.tasks import (
    validation_file_colorizer,
    file_reader_and_checker,
    cr_details_update_func,
    cr_wise_status_modifier_update_func,
)
from dashboard.utils.file_locks import file_lock
from dashboard.utils.region_paths import (
    DEFAULT_REGION,
    format_env_path,
    primary_region,
    selected_region_names,
    task_date_label,
)


glogs = Queue()
# Set by run_task; the module is loaded fresh for every run.
cr_to_region_dict = {}
session_file = None
work_detail_queue = Queue()
text_contents = None
cr_itsm_details_dictionary = None
manual_crs = []
auto_crs = []
manual_crs_attachment_dict = {}
auto_crs_attachment_dict = {}
interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary = None
work_details_cr_hygiene_dictionary = None
task_table_status_dict = None
manual_crs_file_name_status_dict = None
manual_crs_attachment_extension_dict = None
manual_crs_file_content_status_dict = None
manual_crs_attachment_file_content_count_dict = None
manual_crs_attachment_zip_validity_status = None
relationship_nodes_queue = Queue()
tasks_queue = Queue()
queue_ = Queue()
cr_to_circle_dict = {}


def bpms_region_folder(cr: str, date_: datetime) -> str:
    """Filesystem folder for a CR's own region (parent of the BPMS status file).

    Resolves region as ``cr_to_region_dict.get(cr) or DEFAULT_REGION``
    (``"all"``) and formats the parent directory of
    ``BPMS_CR_HYGIENE_CHECKS_FILE`` for ``task_date_label(4, date_)``
    (``dd-Mon-yy``), creating the directory if it does not exist.

    Args:
        cr: CR number used to look up its region in ``cr_to_region_dict``.
        date_: Date used to compute the task 4 folder label.

    Returns:
        str: Absolute or environment-rooted region directory path (created
        on disk).
    """
    region = cr_to_region_dict.get(cr) or DEFAULT_REGION
    folder = os.path.dirname(
        str(format_env_path("BPMS_CR_HYGIENE_CHECKS_FILE", task_date_label(4, date_), region))
    )
    os.makedirs(folder, exist_ok=True)
    return folder


def bpms_manual_cr_design_handler(cr: str, page: Page, date_: datetime, logs: list):
    """Handle technical design download for a manual BPMS CR.

    Appends ``cr`` to global ``manual_crs``, ensures its region folder
    exists via ``bpms_region_folder``, reads the attachment name with
    ``pcm.bpms_crs_attachment_name_getter`` into
    ``manual_crs_attachment_dict[cr]``, and calls
    ``pcm.bpms_manual_crs_attachment_downloader`` to download it into
    ``<region folder>/Install_and_Backout_Plan_Files/<cr>_<circle>/
    Manual_Technical_Design/``. The downloader's return tuple is discarded,
    so ``manual_crs_attachment_dict`` keeps the name found by the getter.

    Args:
        cr: CR number.
        page: Playwright ``Page`` already positioned on the CR in ITSM.
        date_: Night date used to compute the region folder label.
        logs: Mutable log list.

    Returns:
        list: Updated ``logs`` list.

    Raises:
        KeyError: If ``cr`` is absent from ``cr_to_circle_dict``.
    """
    global manual_crs, cr_to_circle_dict
    manual_crs.append(cr)
    # folder = os.path.dirname(str(workbook_file_path))
    folder = bpms_region_folder(cr, date_)
    # print(f"{folder=}")
    
    _, attachment_name, logs = pcm.bpms_crs_attachment_name_getter(cr, page, logs)
    manual_crs_attachment_dict[cr] = attachment_name
    
    _, attachment_name, logs = pcm.bpms_manual_crs_attachment_downloader(cr, folder, cr_to_circle_dict[cr], page, date_, logs)

    return logs
    

def bpms_auto_cr_design_handler(cr: str, page: Page, date_: datetime, logs: list):
    """Handle LLD Automation attachment download for an automated BPMS CR.

    Appends ``cr`` to global ``auto_crs``, ensures its region folder via
    ``bpms_region_folder``, and runs
    ``pcm.bpms_auto_crs_tasks_lld_automation_handler`` which opens the
    CR's ``LLD Automation`` task and downloads the technical design
    attachment into ``<region folder>/Install_and_Backout_Plan_Files/
    <cr>_<circle>/Auto_Technical_Design/``. Stores the returned attachment
    name in ``auto_crs_attachment_dict[cr]``.

    Args:
        cr: CR number.
        page: Playwright ``Page`` positioned on the CR in ITSM.
        date_: Night date used for the region folder label.
        logs: Mutable log list.

    Returns:
        list: Updated ``logs`` list.

    Raises:
        KeyError: If ``cr`` is absent from ``cr_to_circle_dict``.
    """
    global auto_crs, cr_to_circle_dict, auto_crs_attachment_dict
    global tasks_queue
    auto_crs.append(cr)

    # folder = os.path.dirname(str(workbook_file_path))
    folder = bpms_region_folder(cr, date_)
    
    _, attachment, logs = pcm.bpms_auto_crs_tasks_lld_automation_handler(cr, page, folder, cr_to_circle_dict[cr], date_, logs)
    auto_crs_attachment_dict[cr] = attachment
    return logs


def design_type_identifier(design_type: str):
    """Classify technical design notes text as manual or auto.

    Args:
        design_type: Text to test (callers pass ``design_type.lower()``).

    Returns:
        str: ``"manual"`` if the case-sensitive substring ``"manual"`` is
        present in ``design_type``, otherwise ``"auto"``.
    """
    if "manual" in design_type:
        return "manual"
    else:
        return "auto"


def first_download_itsm_thread_task(
    cr_batch: List[AnyStr], date_: datetime, session_file: Optional[str] = None
):
    """Run pass-1 ITSM downloads and work-detail scraping for one CR batch.

    Launches its own Playwright instance and headed Chromium
    (``headless=False``, ``executable_path=pcm.get_browser()``), opens a
    context from ``session_file`` (or ``os.getenv("ITSM_SESSION_FILE")``),
    and opens the ITSM change-management page via ``pcm.new_page_opener``.
    Pre-creates each CR's region folder with ``bpms_region_folder``.

    Per CR in ``cr_batch``:
    - Searches the CR, reads the work details table via
      ``pcm.work_detail_table_reader`` (coercing ``Files`` to int and
      ``Notes`` to string) and puts ``(cr, work_details_table)`` onto
      ``work_detail_queue``.
    - When a row with exact ``Type == 'Backout Plan'`` has ``Files > 0``,
      downloads it via ``pcm.call_with_modal_ack(pcm.backout_plan_downloader,
      ..., max_retries=2)`` into ``<region folder>/<cr>_<circle>/Backout Plans``.
      ``token_for_locking`` is threaded across calls and updated from each
      result (tracks whether plan-lock radio handling is still needed).
      Defaults to ``["Not Available", "Not Available"]`` when not found.
    - Same for exact ``Type == 'Test Plan'`` via ``pcm.test_plan_downloader``
      into ``<region folder>/<cr>_<circle>/Test Plans``.
    - Puts ``(cr, backout_plan_availability_list, test_plan_availability_list)``
      onto ``queue_``.
    - If a ``Type`` starts with ``"technical"`` and ends with ``"design"``
      (case-insensitive after strip), reads its first-row ``Notes`` and
      dispatches to ``bpms_manual_cr_design_handler`` when
      ``design_type_identifier(notes.lower()) == "manual"``, else
      ``bpms_auto_cr_design_handler``. When no such row exists, defaults
      to ``bpms_auto_cr_design_handler``.

    Args:
        cr_batch: CR numbers assigned to this worker thread.
        date_: Night date used for per-region output folder paths.
        session_file: Optional ITSM storage-state JSON path.

    Returns:
        None. Results are delivered through queues and global dicts.

    Side effects:
        Writes downloaded plan/design files and directories, enqueues to
        ``work_detail_queue`` and ``queue_``, pushes logs to global
        ``glogs``, and closes page/context/browser and stops Playwright in
        ``finally`` (setting a local ``stop_Event`` not read elsewhere).

    Raises:
        Exception: Any error inside the batch is logged, forwarded to
            ``glogs`` in ``finally``, and re-raised so ``future.result()``
            in ``first_itsm_job_starter`` fails.
    """
    global glogs, queue_
    global work_detail_queue
    
    stop_Event = Event()
    with sync_playwright() as thread_playwright_instance:
        browser = thread_playwright_instance.chromium.launch(
            headless=False,
            executable_path=pcm.get_browser()
        )
        logs = []
        thread_context = browser.new_context(
            storage_state=session_file or os.getenv("ITSM_SESSION_FILE")
        )
        try:
            thread_page, logs =pcm.new_page_opener(thread_context, logs)
            # Lock-state token threaded through plan downloads via call_with_modal_ack.
            token_for_locking = True
            # Each CR's plans are downloaded into the CR's own region folder.
            for cr in cr_batch:
                bpms_region_folder(cr, date_)
            i = 0
            while i < len(cr_batch):
                cr = cr_batch[i]
                print(f"\n\n{cr=}")
                logs = pcm.search_for_cr(thread_page, cr, logs)
                _, work_details_table = pcm.work_detail_table_reader(thread_page, cr)
                # print(f"{work_details_table=}\n")
                work_details_table["Files"] = pd.to_numeric(work_details_table["Files"], errors="coerce").fillna(0).astype(int)
                # print(f"{work_details_table['Files']=}\n")
                work_details_table["Notes"] = work_details_table["Notes"].fillna("").astype(str) # NA, N/A, NaN, naN, etc.
                # print(f"{work_details_table['Notes']=}\n")
                type_values = work_details_table["Type"].astype(str).str.strip().values.tolist()
                # print(f"{type_values=}\n")
                print(f'{work_details_table=}\n\n')
                work_detail_queue.put((cr, work_details_table))
                
                backout_plan_found = False
                    
                backout_plan_df = work_details_table[
                    (work_details_table['Type'].astype(str).str.strip() == 'Backout Plan')
                    ]

                print(f"{backout_plan_df=}\n")

                if not backout_plan_df.empty:
                    backout_plan_found = True if backout_plan_df.iloc[0]['Files'] > 0 else False
                
                print(f"{backout_plan_found=}\n")
                backout_plan_availability_list = ["Not Available", "Not Available"]
                # Downloads return ([availability, name], token, logs) with max_retries=2.
                if backout_plan_found:
                    # ---Backout plan (may trigger modal) ---
                    backout_plan_availability_list, token_for_locking, logs = (
                        pcm.call_with_modal_ack(
                            pcm.backout_plan_downloader,
                            thread_page,
                            bpms_region_folder(cr, date_),
                            cr,
                            cr_to_circle_dict[cr],
                            token_for_locking,
                            date_,
                            logs,
                            max_retries=2,
                        )
                    )
                    
                test_plan_found = False
                
                test_plan_df = work_details_table[
                    (work_details_table['Type'].astype(str).str.strip() == 'Test Plan')
                    ]
                
                if not test_plan_df.empty:
                    test_plan_found = True if test_plan_df.iloc[0]['Files'] > 0 else False

                test_plan_availability_list = ["Not Available", "Not Available"]
                if test_plan_found:
                    # --- Test plan (may trigger modal) ---
                    test_plan_availability_list, token_for_locking, logs = (
                        pcm.call_with_modal_ack(
                            pcm.test_plan_downloader,
                            thread_page,
                            bpms_region_folder(cr, date_),
                            cr,
                            cr_to_circle_dict[cr],
                            token_for_locking,
                            date_,
                            logs,
                            max_retries=2,
                        )
                    )
                    print(f"{cr = }, test_plan_downloaded = {test_plan_availability_list}")
                
                if queue_:
                        queue_.put(
                            (
                                cr,
                                backout_plan_availability_list,
                                test_plan_availability_list,
                            )
                        )
                
                
                if any(x.strip().lower().startswith("technical") and x.strip().lower().endswith("design") for x in type_values):
                    temp_df = work_details_table[
                        (
                            work_details_table["Type"].astype(str).str.strip().str.lower().str.startswith('technical')
                        )
                        &
                        (
                            work_details_table["Type"].astype(str).str.strip().str.lower().str.endswith('design')
                        )
                    ]
                    design_type = str(temp_df.iloc[0, temp_df.columns.get_loc("Notes")]).strip()
                    
                    # Manual only when Technical Design notes contain 'manual'; else auto.
                    match(design_type_identifier(design_type.lower())):
                        case "manual":
                            logs = bpms_manual_cr_design_handler(cr, thread_page, date_, logs)
                        
                        case "auto":
                            logs = bpms_auto_cr_design_handler(cr, thread_page, date_, logs)
                        
                            
                else:
                    logs = bpms_auto_cr_design_handler(cr, thread_page, date_, logs)
                
                
                i += 1
        
        except Exception as e:
            logs.append(
                f"{str(e.__class__.__name__)}\n{traceback.format_exc()}\n\n{e}"
            )
            raise
                
        finally:
            if glogs:
                for element in logs:
                    glogs.put(_make_serializable(element))

            if thread_page:
                thread_page.close()
                del thread_page
            
            if thread_context:
                thread_context.close()
                del thread_context
            
            if browser:
                browser.close()
                del browser
            
            if thread_playwright_instance:
                thread_playwright_instance.stop()
                del thread_playwright_instance
            
            stop_Event.set()


def second_cr_hygiene_itsm_thread_task(
    cr_batch: List[AnyStr], logs: list, session_file: Optional[str] = None
):
    """Run pass-2 ITSM relationship and task-table scraping for one CR batch.

    Launches headed Chromium with its own Playwright instance and storage
    state, opens the ITSM change-management page, loads the service-plus
    label tuple once into global ``text_contents`` when it is None, then
    for each CR in ``cr_batch`` searches the CR and enqueues:
    - ``(cr, relationship_nodes)`` from ``pcm.relationship_nodes_handler``
      onto ``relationship_nodes_queue``.
    - ``(cr, tasks_df)`` from ``pcm.bpms_tasks_tab_getter`` onto
      ``tasks_queue``.

    Args:
        cr_batch: CR numbers to process in this worker.
        logs: Accepted log list parameter; rebound to a fresh local list
            at start, so the caller's list is not appended directly.
        session_file: Optional ITSM storage-state JSON path.

    Returns:
        None. Results go through queues; logs are pushed to ``glogs``.

    Raises:
        Does not propagate batch exceptions: the ``except Exception``
        block appends the traceback to the local ``logs`` and SWALLOWS the
        error (forwarded to ``glogs`` in ``finally``), so failed CRs/batches
        may simply be missing from the queues. Playwright launch errors
        before ``try`` (if any) would still propagate.
    """
    global relationship_nodes_queue, text_contents
    global tasks_queue
    global glogs
    
    stop_Event = Event()
    with sync_playwright() as thread_playwright_instance:
        browser = thread_playwright_instance.chromium.launch(
            headless=False,
            executable_path=pcm.get_browser()
        )
        thread_context = browser.new_context(
            storage_state=session_file or os.getenv("ITSM_SESSION_FILE")
        )
        logs = []
        try:
            thread_page, logs =pcm.new_page_opener(thread_context, logs)
            # Reuse cached service-plus labels across CRs to avoid menu re-reads.
            if text_contents is None:
                text_contents = pcm.get_service_plus_list(thread_page)
                
            i = 0
            while i < len(cr_batch):
                cr = cr_batch[i]
                logs = pcm.search_for_cr(thread_page, cr, logs)
                
                relationship_nodes_queue.put(
                    pcm.relationship_nodes_handler(thread_page, cr, text_contents)
                )
                
                tasks_queue.put(
                    pcm.bpms_tasks_tab_getter(cr, thread_page)
                )
        
                i += 1
        
        except Exception as e:
            logs.append(
                f"{str(e.__class__.__name__)}\n{traceback.format_exc()}\n\n{e}"
            )
                
        finally:
            if glogs:
                for element in logs:
                    glogs.put(_make_serializable(element))
            
            if thread_page:
                thread_page.close()
                del thread_page
            
            if thread_context:
                thread_context.close()
                del thread_context
            
            if browser:
                browser.close()
                del browser
            
            if thread_playwright_instance:
                thread_playwright_instance.stop()
                del thread_playwright_instance
            
            stop_Event.set()


def first_itsm_job_starter(
    df: pd.DataFrame, 
    logs: list, 
    task:dict, 
    runtime:dict, 
    timestamp_fn: Callable, 
    user_email:str,
    date_: datetime
):
    """Create/reuse an ITSM session and run pass-1 download workers.

    Extracts unique stripped ``CR No`` values (dropping ``NaN``/``"TempNA"``).
    When non-empty, batches CRs into chunks of 10 via ``bm.main_method``
    (returns ``logs`` unchanged if batch creation fails). Loops
    ``while not session_created`` with no attempt cap calling
    ``pcm.session_maker`` (a headed login that writes storage state to
    ``pcm.get_itsm_session_file_path(runtime)``) until it returns True.

    Then runs ``first_download_itsm_thread_task`` for each batch in a
    ``ThreadPoolExecutor(max_workers=5)`` and waits on ``future.result()``
    for every future. Does NOT log out here (``pcm.session_breaker`` is
    commented out) so the session state file remains available for pass 2.
    Drains ``glogs`` into ``logs`` and returns it.

    Args:
        df: DataFrame containing ``CR No``.
        logs: Mutable log list.
        task: Task dict with ``name`` (used by ``session_maker``).
        runtime: Runtime dict (auth prompt flags/events, run_key, status).
        timestamp_fn: Timestamp callable.
        user_email: ITSM account email for login.
        date_: Night date passed to download workers.

    Returns:
        list: ``logs`` with worker messages from ``glogs`` merged in.

    Raises:
        Exception: Propagates ``pcm.session_maker`` errors or worker
            exceptions surfaced by ``future.result()``. There is no
            ``CustomException`` wrapper or account-level lock here.
    """
    global glogs 
    unique_crs_in_df = df["CR No"].fillna("TempNA").astype(str).str.strip().unique()
    unique_crs_in_df = unique_crs_in_df[unique_crs_in_df != "TempNA"]
    
    if unique_crs_in_df.size > 0:
        batch_creation_success, batches, logs = bm.main_method(
                unique_crs_in_df.tolist(),
                logs
            )

        if batch_creation_success:
            logs.append(
                f"Created {len(batches)} batches from {unique_crs_in_df.size} CRs"
            )
        
            session_created = None
            session_file = pcm.get_itsm_session_file_path(runtime)

            # Unbounded retry loop until session_maker returns True (no max attempts).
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
                        first_download_itsm_thread_task, batch, date_, session_file
                    )
                    for batch in batches
                ]

                for future in futures:
                    future.result()
            
            # pcm.session_breaker()

            if glogs:
                while not glogs.empty():
                    logs.append(glogs.get())
    return logs


def second_itsm_job_starter(
    df: pd.DataFrame,
    logs: list, 
    task:dict, 
    runtime:dict, 
    timestamp_fn: Callable, 
    user_email:str,
    date_: datetime
):    
    """Run pass-2 ITSM scraping workers reusing or creating a session.

    Mirrors ``first_itsm_job_starter`` for CR filtering and 10-item
    batching via ``bm.main_method`` (returns ``logs`` early when no CRs or
    batch creation fails). Resolves ``session_file`` via
    ``pcm.get_itsm_session_file_path(runtime)`` and only calls
    ``pcm.session_maker`` (unbounded loop until True) when that session
    file does not already exist.

    Submits ``second_cr_hygiene_itsm_thread_task`` per batch to a
    ``ThreadPoolExecutor(max_workers=5)`` and awaits all futures via
    ``future.result()``. Calls ``pcm.session_breaker(runtime=runtime)`` to
    log out when the session file exists, then drains ``glogs`` into
    ``logs``. Does not hold ``pcm.itsm_account_lock``.

    Args:
        df: DataFrame containing ``CR No``.
        logs: Mutable log list (passed to workers, which rebind it locally).
        task: Task dict passed to ``session_maker``.
        runtime: Runtime dict used for session path and logout.
        timestamp_fn: Timestamp callable.
        user_email: ITSM account email.
        date_: Accepted for signature symmetry with pass 1; not used.

    Returns:
        list: ``logs`` with ``glogs`` entries appended.

    Raises:
        Exception: From ``session_maker``, ``pcm.session_breaker``, or
            ``future.result()`` (though worker bodies catch their own
            runtime errors and rarely raise to the future).
    """
    global glogs
    unique_crs_in_df = df["CR No"].fillna("TempNA").astype(str).str.strip().unique()
    unique_crs_in_df = unique_crs_in_df[unique_crs_in_df != "TempNA"]
    
    if unique_crs_in_df.size > 0:
        batch_creation_success, batches, logs = bm.main_method(
            unique_crs_in_df.tolist(),
            logs
        )

        if batch_creation_success:
            logs.append(
                f"Created {len(batches)} batches from {unique_crs_in_df.size} CRs"
            )
        
            session_created = None
            session_file = pcm.get_itsm_session_file_path(runtime)
            # Reuses pass 1 storage-state file when present; logs in only if missing.
            if not os.path.exists(session_file):
                os.makedirs(os.path.dirname(session_file), exist_ok=True)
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
                        second_cr_hygiene_itsm_thread_task, batch, logs, session_file
                    )
                    for batch in batches
                ]

                for future in futures:
                    future.result()
            
            if os.path.exists(session_file):
                pcm.session_breaker(runtime=runtime)
            
            while not glogs.empty():
                logs.append(
                    glogs.get()
                )
    return logs


def plan_files_cr_hygiene():
    """Extract test plan and service impact notes from ITSM work details.

    BPMS variant of the task 2 helper: writes ONLY ``Test_plan_notes`` and
    ``Service_impact_assessment_notes`` into the global
    ``work_details_cr_hygiene_dictionary[cr]`` (attachment availability
    for BPMS comes from pass-1 plan download results instead). Takes the
    first (latest) row whose ``Type`` starts with ``test`` or
    ``"service impact"`` (case-insensitive after strip); ``Files`` and
    ``Notes`` are normalised first. Puts a progress message on ``glogs``
    when ``glogs`` is truthy. Returns None.

    Side effects:
        Mutates ``work_details_cr_hygiene_dictionary`` and ``glogs``.
    """
    global work_details_cr_hygiene_dictionary
    global cr_itsm_details_dictionary
    global glogs
    
    if glogs:
        glogs.put(_make_serializable("Checking Plan Files CR hygiene..."))
        
    if cr_itsm_details_dictionary:
        cr_list = list(cr_itsm_details_dictionary.keys())
        i = 0
        while i < len(cr_list):
            cr = cr_list[i]
            cr_df = cr_itsm_details_dictionary[cr]["work_details"]
            
            cr_df["Files"] = pd.to_numeric(cr_df["Files"], errors="coerce").fillna(0).astype(int)
            cr_df["Notes"] = cr_df["Notes"].fillna("").astype(str) # NA, N/A, NaN, naN, etc.
            type_values = cr_df["Type"].astype(str).str.strip().values.tolist()
            
            work_details_cr_hygiene_dictionary[cr]["Test_plan_notes"] = ""
            work_details_cr_hygiene_dictionary[cr]["Service_impact_assessment_notes"] = ""
            
            # if "Test Plan" in type_values:
            if any(x.strip().lower().startswith("test") for x in type_values):
                test_plan_df = cr_df.loc[cr_df["Type"].astype(str).str.strip().str.lower().str.startswith("test")]
                test_plan_notes_in_latest_entry = str(test_plan_df.iloc[0, test_plan_df.columns.get_loc("Notes")])
                
                if len(test_plan_notes_in_latest_entry) > 0:
                    work_details_cr_hygiene_dictionary[cr]["Test_plan_notes"] = test_plan_notes_in_latest_entry
            
                
            
            # if 'Service Impact Assessment' in type_values:
            if any(x.strip().lower().startswith("service impact") for x in type_values):
                service_impact_assessment_df = cr_df.loc[cr_df["Type"].astype(str).str.strip().str.lower().str.startswith("service impact")]
                service_impact_assessment_notes_in_latest_entry = str(service_impact_assessment_df.iloc[0, service_impact_assessment_df.columns.get_loc("Notes")])
                
                if len(service_impact_assessment_notes_in_latest_entry) > 0:
                    work_details_cr_hygiene_dictionary[cr]["Service_impact_assessment_notes"] = service_impact_assessment_notes_in_latest_entry
            
            i += 1
            
            
def cr_pre_hygiene_dictionary_maker():
    """Merge pass-1 and pass-2 queues into per-CR ITSM detail dictionaries.

    Drains ``queue_`` (plan download tuples), ``relationship_nodes_queue``,
    ``work_detail_queue`` and ``tasks_queue`` into lists, and raises
    ``CustomException`` if all four lengths are not equal. Otherwise pairs
    entries by position ``i`` across all four lists (relying on positional
    correspondence between queues populated by concurrent workers) and
    populates ``cr_itsm_details_dictionary`` keys:
    - ``"relationship_nodes"`` (list/array/tuple else ``[]``) and
      ``cr_to_relationship_node_count_dictionary[cr]`` with its length.
    - ``"work_details"`` (DataFrame from ``work_detail_list[i]``).
    - ``"tasks_details"`` (DataFrame from ``tasks_details_list[i]``).
    - ``"backout_plan_details"`` = ``items[i][1][0][0]`` and
      ``"test_plan_details"`` = ``items[i][2][0][0]`` (double-indexed first
      element of each plan availability list).

    Pushes ``"Compiling Data from ITSM..."`` to ``glogs`` when truthy.
    Returns None.

    Raises:
        CustomException: When queue lengths differ, or ``IndexError`` if a
            plan availability entry is too short for ``[0][0]``.
    """
    global glogs, relationship_nodes_queue, work_detail_queue
    global cr_itsm_details_dictionary, cr_to_relationship_node_count_dictionary
    if glogs:
        glogs.put("Compiling Data from ITSM...")
        
    relationship_nodes_list = []
    work_detail_list = []
    tasks_details_list = []
    items = []
    
    while not queue_.empty():
        items.append(queue_.get())
    
    while not relationship_nodes_queue.empty():
        relationship_nodes_list.append(relationship_nodes_queue.get())
    
    while not work_detail_queue.empty():
        work_detail_list.append(work_detail_queue.get())
        
    while not tasks_queue.empty():
        tasks_details_list.append(tasks_queue.get())

    # print(f"{relationship_nodes_list=}\n")
    # print(f"{len(relationship_nodes_list)=}\n")
    # print(f"{work_detail_list=}\n")
    # print(f"{len(work_detail_list)=}\n")
    # print(f"{tasks_details_list=}\n")
    # print(f"{len(tasks_details_list)=}\n\n")
    
    if len(relationship_nodes_list) == len(work_detail_list) == len(tasks_details_list) == len(items):
        i = 0
        while i < len(relationship_nodes_list):
            cr, relationship_nodes = relationship_nodes_list[i]
            if isinstance(relationship_nodes, (list, np.ndarray, tuple)):
                cr_itsm_details_dictionary[cr]["relationship_nodes"] = relationship_nodes
                cr_to_relationship_node_count_dictionary[cr] = len(relationship_nodes)
            else:
                cr_itsm_details_dictionary[cr]["relationship_nodes"] = []
                cr_to_relationship_node_count_dictionary[cr] = 0
            
            neo_cr, work_details = work_detail_list[i]
            neo_neo_cr, tasks_details = tasks_details_list[i]
            cr_itsm_details_dictionary[neo_cr]["work_details"] = work_details
            cr_itsm_details_dictionary[neo_neo_cr]["tasks_details"] = tasks_details
            
            neo_neo_neo_cr = items[i][0]
            cr_itsm_details_dictionary[neo_neo_neo_cr]["backout_plan_details"] = items[i][1][0][0]
            cr_itsm_details_dictionary[neo_neo_neo_cr]["test_plan_details"] = items[i][2][0][0]
            
            i += 1
            
    else:
        raise CustomException(
            " CR Work Details, CR Relationship Details, and Tasks Details length Mismatch!!",
            "Relationship Nodes, Work Details, and Tasks Details are not equal in number!!",
        )


def tasks_tables_checker(df: pd.DataFrame):
    """Validate required BPMS tasks and their statuses per CR.

    Builds ``task_table_status_dict[cr]`` (``"Valid"`` or ``"Invalid"``)
    from ``cr_itsm_details_dictionary[cr]["tasks_details"]``. Required
    task substrings (matched case-insensitively against lowercased
    ``Name`` values in the table) and expected lowercased ``Status``
    values are:
    - ``"LLD Automation"`` -> ``"closed"``
    - ``"Design Validation"`` -> ``"closed"``
    - ``"Design Check"`` -> ``"closed"``
    - ``"Buffer_Task"`` -> ``"assigned"`` (matched as ``"buffer_task"``)

    Status comparison checks the first row whose ``Name`` contains the
    required key (compared against the lowercase expected status string).
    ``"Valid"`` requires a non-empty DataFrame containing all four task
    names and matching statuses; missing CRs/tables default to
    ``"Invalid"``. Mutates global ``task_table_status_dict``; returns None.

    Args:
        df: DataFrame with ``CR No`` (``NaN`` converted to ``"TempNA"`` and
            skipped).
    """
    global task_table_status_dict, cr_itsm_details_dictionary
    # Required task-name substrings mapped to expected lowercase statuses.
    required_tasks_dict = {
        "LLD Automation": "closed",
        "Design Validation": "closed",
        "Design Check": "closed",
        "Buffer_Task": "assigned"
    }
    
    unique_crs = df["CR No"].fillna("TempNA").astype(str).str.strip().unique()
    unique_crs = unique_crs[unique_crs != "TempNA"]
    required_tasks_entries = list(required_tasks_dict.keys())
    
    i = 0
    while i < unique_crs.size:
        cr = unique_crs[i]
        result = "Invalid"
        if cr in cr_itsm_details_dictionary:
            task_table = cr_itsm_details_dictionary[cr]["tasks_details"]
            
            if isinstance(task_table, pd.DataFrame):
                if not task_table.empty:
                    task_table["Name"] = task_table["Name"].fillna("TempNA").astype(str).str.strip().str.lower()
                    task_table["Status"] = task_table["Status"].fillna("TempNA").astype(str).str.strip().str.lower()
                    
                    names_array = task_table["Name"].unique()
                    names_array = names_array[names_array != "TempNA"]
                    
                    if all(
                        map(
                            lambda entry: any(
                                entry.lower() in name for name in names_array
                            ),
                            required_tasks_entries
                        )
                    ):
                        if all(
                            map(lambda entry: required_tasks_dict[entry] == (task_table[task_table["Name"].str.contains(entry.lower())]).iloc[0, task_table.columns.get_loc("Status")],
                                required_tasks_entries)
                        ):
                            result = "Valid"
        
        task_table_status_dict[cr] = result
        
        i += 1
        
        
def zipfile_checker(path: str):
    # print(f"zipfile_checker {path = }")
    """Check whether a path points to a valid ZIP archive.

    Args:
        path: File path converted via ``str(path)``.

    Returns:
        bool: Result of ``zipfile.is_zipfile(path)``, or False if
        ``zipfile.BadZipFile`` is raised.
    """
    try:
        return zipfile.is_zipfile(str(path))
    
    except zipfile.BadZipFile:
        return False
        
        
def manual_installed_files_checker(
    df: pd.DataFrame, 
    date_: datetime
):
    # dictionaries to be filled here
    """Validate manual design attachment zips against the BPMS reference DB.

    Reads ``os.getenv('BPMS_DB')`` sheet ``'BPMS_DB'`` and builds maps from
    stripped ``ACTIVITY NAME`` to expected ``FOLDER NAME`` (zip base name)
    and to the list of expected member file stems (``FILE NAME`` split on
    ``,``).

    For each unique ``CR No`` in ``df``:
    - Only CRs whose ``Activity Description`` is in the reference workbook
      are fully evaluated; all other CRs get False in all five status dicts.
    - Records extension check (``Path(...).suffix == ".zip"``).
    - Resolves the downloaded attachment path as
      ``<region folder>/Install_and_Backout_Plan_Files/<dd-Mon-yyyy>/
      <cr>_<circle>/Manual_Technical_Design/<attachment_name>`` (note the
      ``dd-Mon-yyyy`` date subfolder, whereas the downloader saves directly
      under ``Install_and_Backout_Plan_Files/<cr>_<circle>/...``).
    - Checks zip validity (``zipfile_checker``), zip base name
      (``attachment.split('.')[0]`` equals ``FOLDER NAME``), member count
      equality (count of ``namelist()`` entries; for ``.zip`` files compared
      after stripping extensions via ``split('.')[0]``), and, for ``.zip``
      files, set containment of expected stems.
    - Quirk in the non-``.zip`` branch: even when ``file_content_count`` is
      True it only evaluates ``manual_crs_file_content_status_dict[cr]``
      without assigning, leaving its prior value (or ``False`` default).

    Args:
        df: CR DataFrame with ``CR No`` and ``Activity Description``
            (typically pre-filtered to manual CRs by ``run_task``).
        date_: Night date used for region folder label and the
            ``dd-Mon-yyyy`` subfolder in the attachment path.

    Returns:
        None. Populates the global dicts:
        ``manual_crs_attachment_extension_dict``,
        ``manual_crs_attachment_zip_validity_status``,
        ``manual_crs_file_name_status_dict``,
        ``manual_crs_attachment_file_content_count_dict`` and
        ``manual_crs_file_content_status_dict``.

    Raises:
        KeyError: If ``cr`` is missing from ``manual_crs_attachment_dict``
            or ``cr_to_circle_dict`` for a listed activity.
    """
    global manual_crs_file_name_status_dict
    global manual_crs_file_content_status_dict
    global manual_crs_attachment_zip_validity_status
    global manual_crs_attachment_extension_dict
    global manual_crs_attachment_file_content_count_dict
    
    # dictionaries got filled from main method
    global manual_crs_attachment_dict
    # global workbook_file_path
    global cr_to_circle_dict
    
    unique_crs = df['CR No'].astype(str).str.strip().unique()
    
    # wkbk = pd.ExcelFile(workbook_file_path, engine='openpyxl')
    # Reference mapping from activity names to expected zip and member names.
    wkbk = pd.ExcelFile(os.getenv('BPMS_DB'), engine='openpyxl')
    bpms_db_df = wkbk.parse('BPMS_DB')
    wkbk.close()
    del wkbk
    
    # print(bpms_db_df, "\n\n")
    
    # print(f'{manual_crs_attachment_dict = }\n\n')
    
    bpms_activity_name_to_folder_name_dict = dict(
        zip(
            bpms_db_df["ACTIVITY NAME"].astype(str).str.strip(),
            bpms_db_df["FOLDER NAME"].astype(str).str.strip()
        )
    )
    # print(f"{bpms_activity_name_to_folder_name_dict = }", "\n\n")
    
    bpms_activity_name_to_file_contents_dict = dict(
        zip(
            bpms_db_df["ACTIVITY NAME"].astype(str).str.strip(),
            bpms_db_df["FILE NAME"].astype(str).str.strip().str.split(',')
        )
    )
    # print(f"{bpms_activity_name_to_file_contents_dict =}", "\n\n")
    
    bpms_activity_name_list = list(bpms_activity_name_to_folder_name_dict.keys())
    # workbook_folder = os.path.dirname(str(workbook_file_path))
    # install_plan_and_test_plan_folder = Path(workbook_folder).joinpath(str(TODAY_CR_DATE_FOLDER))
    # Each CR's manual design attachments live under its own region folder.
    
    i = 0
    while i < unique_crs.size:
        cr = unique_crs[i]
        temp_df = df[df["CR No"].astype(str).str.strip() == cr]
        activity_description = str(temp_df.iloc[0, temp_df.columns.get_loc('Activity Description')]).strip()
        
        # print(f"{activity_description = }\n\n")
        
        if activity_description in bpms_activity_name_list:
            extension_check = (Path(manual_crs_attachment_dict[cr]).suffix == ".zip")
            
            manual_crs_attachment_extension_dict[cr] = extension_check
             
            cr_folder_content = Path(
                os.path.dirname(
                    str(
                        format_env_path(
                            "BPMS_CR_HYGIENE_CHECKS_FILE",
                            task_date_label(4, date_),
                            cr_to_region_dict.get(cr) or DEFAULT_REGION,
                        )
                    )
                )
            ).joinpath(
                "Install_and_Backout_Plan_Files",
                f"{date_.strftime('%d-%b-%Y')}",
                f"{cr}_{cr_to_circle_dict[cr]}",
                "Manual_Technical_Design",
                manual_crs_attachment_dict[cr]
            )
            
            # print(f"{cr_folder_content = }")
            
            if extension_check:
                file_type_check = zipfile_checker(str(cr_folder_content))
                manual_crs_attachment_zip_validity_status[cr] = file_type_check
                
                if file_type_check:
                    required_file_name = bpms_activity_name_to_folder_name_dict[activity_description]
                    
                    file_name_check = (required_file_name == (str(manual_crs_attachment_dict[cr]).split('.')[0]))
                    manual_crs_file_name_status_dict[cr] = file_name_check
                    
                    with zipfile.ZipFile(str(cr_folder_content), 'r') as zip_ref:
                        zip_file_contents = zip_ref.namelist()
                        zip_file_contents = [str(element).split('.')[0] for element in zip_file_contents]
                        
                        # print(f"{zip_file_contents = }\n\n")
                        
                        file_content_count = (len(zip_file_contents) == len(bpms_activity_name_to_file_contents_dict[activity_description]))
                        manual_crs_attachment_file_content_count_dict[cr] = file_content_count
                        
                        if file_content_count:
                            require_file_content_filenames = bpms_activity_name_to_file_contents_dict[activity_description]
                            file_content_filename_check = True if len(set(require_file_content_filenames) - set(zip_file_contents)) == 0 else False
                            
                            manual_crs_file_content_status_dict[cr] = file_content_filename_check
                        
                        else:
                            manual_crs_file_content_status_dict[cr] = False
                
                else:
                    manual_crs_file_name_status_dict[cr] = False
                    manual_crs_attachment_file_content_count_dict[cr] = False
                    manual_crs_file_content_status_dict[cr] = False
            
            else:              
                file_type_check = zipfile_checker(str(cr_folder_content))
                manual_crs_attachment_zip_validity_status[cr] = file_type_check
                
                if file_type_check:
                    required_file_name = bpms_activity_name_to_folder_name_dict[activity_description]
                    
                    file_name_check = (required_file_name == (str(manual_crs_attachment_dict[cr]).split('.')[0]))
                    manual_crs_file_name_status_dict[cr] = file_name_check
                    
                    with zipfile.ZipFile(str(cr_folder_content), 'r') as zip_ref:
                        zip_file_contents = zip_ref.namelist()
                        
                        file_content_count = (len(zip_file_contents) == len(bpms_activity_name_to_file_contents_dict[activity_description]))
                        manual_crs_attachment_file_content_count_dict[cr] = file_content_count
                        
                        if file_content_count:
                            # Bare lookup (no assignment): keeps prior value or defaultdict False.
                            manual_crs_file_content_status_dict[cr]
                        
                        else:
                            manual_crs_file_content_status_dict[cr] = False
                
                else:
                    manual_crs_file_name_status_dict[cr] = False
                    manual_crs_attachment_file_content_count_dict[cr] = False
                    manual_crs_file_content_status_dict[cr] = False
        
        else:
            manual_crs_attachment_extension_dict[cr] = False
            manual_crs_attachment_zip_validity_status[cr] = False
            manual_crs_file_name_status_dict[cr] = False
            manual_crs_attachment_file_content_count_dict[cr] = False
            manual_crs_file_content_status_dict[cr] = False
        i += 1


def circle_checker(df: pd.DataFrame):
    """Build a per-CR circle validity map into ``cr_to_circle_checker_dictionary``.

    Sets the module global to ``{cr: (circle != "TempNA")}`` from ``df``
    indexed by ``CR No``. Note the global name here ends in
    ``_checker_dictionary`` (unlike ``cr_to_circle_dict`` in ``run_task``)
    and is not read elsewhere in this module. Returns None.

    Args:
        df: DataFrame containing ``CR No`` and ``Circle``.
    """
    global cr_to_circle_checker_dictionary
    # df["Circle"] = df["Circle"].where(df["Circle"].notna(), "TempNA")
    # print(f"{df.columns.to_list() = }")
    # print(f"{df.columns.get_loc("Circle") = }")
    # df["Circle"] = df["Circle"].fillna("TempNA")
    
    cr_to_circle_checker_dictionary = {
        cr: (circle != "TempNA") for cr, circle in df.set_index("CR No")["Circle"].to_dict().items()
    }
    
    
def interdomain_kpi_activity_name_interdomain_kpi_required_check(
    df: pd.DataFrame
):
    """Compute inter-domain KPI consistency flags for each CR.

    Identical rule set to the task 2 helper: populates
    ``interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary[cr]``
    with booleans ``"Inter-Domain KPI Required"`` and
    ``"Inter-Domain Measuring KPIs"``. When ``Inter-Domain Activity`` is
    ``"yes"``, requires ``Inter-Domain KPI Required == "yes"`` and a real
    measuring KPI value (not in ``no``, ``none``, ``na``, ``n/a``, empty,
    ``tempna``, ``nan``); measuring KPIs are also checked when KPI Required
    is ``"yes"`` regardless of activity. Mutates the global dict; returns None.

    Args:
        df: DataFrame with ``CR No`` and the three inter-domain columns.

    Side effects:
        Updates the module-global inter-domain check dictionary.
    """
    global interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary
    
    if interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary is not None and df is not None:
        crs = df["CR No"].astype(str).str.strip().unique()
        i = 0
        while i < len(crs):
            cr = crs[i]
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
                
                if required_value == "yes":
                    if required_interdomain_measuring_kpi_value not in ["no", "none", "na", "n/a", "", "tempna", "nan"]:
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

    
    
def interdomain_measuring_kpis_remarks_lambda_func(x:str) -> str:   
    # Literal substring check for 'none|na|n/a', not regex alternation.
    """Format inter-domain measuring KPI text for the summary column.

    Args:
        x: Input value.

    Returns:
        str: ``"Not Mentioned"`` if ``x`` is ``pd.isna`` or its stripped
        lowercase form contains the literal substring ``"none|na|n/a"``
        (``__contains__`` is a literal substring test, not regex), else
        ``str(x).strip()``.
    """
    return "Not Mentioned" if pd.isna(x) or str(x).strip().lower().__contains__('none|na|n/a') else str(x).strip()

            
def risk_remarks_func(row: pd.Series) -> str:
    """Compute ``Risk Remarks`` (``"Valid"`` or ``"Invalid"``) for a row.

    Same implementation as task 2: an initial ``"Invalid"`` assignment for
    blank/``"NA"`` Impact or Risk is overwritten by the second ``if/else``.
    Returns ``"Invalid"`` only when ``Risk`` lowercased equals
    ``"1-extensive/widespread"`` and ``Impact`` lowercased starts with
    ``"nsa"``, ``"non-service"``, ``"not service"`` or ``"non service"``;
    otherwise returns ``"Valid"``.

    Args:
        row: ``pd.Series`` containing ``Impact`` and ``Risk``.

    Returns:
        str: ``"Invalid"`` or ``"Valid"``.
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
    
    # The else below pairs with this if and overwrites missing-value Invalid.
    if risk_value.lower() == "1-extensive/widespread" and impact_value.lower().startswith(("nsa", "non-service", "not service", "non service")):
        result = "Invalid"
    
    else:
        result = "Valid"
    
    return result


def manual_dld_name_status_remarks_maker_func(cr: str) -> Literal["Valid", "Invalid", "Corrupt", ""]:
    """Summarize manual DLD container/name checks for one CR.

    Args:
        cr: CR number.

    Returns:
        Literal["Valid", "Invalid", "Corrupt", ""]:
        - ``""`` when ``cr`` is absent from
          ``manual_crs_attachment_zip_validity_status``.
        - ``"Corrupt"`` when its zip-validity flag is False.
        - ``"Valid"`` only when extension status (``.zip`` suffix) AND file
          name status are both True (missing keys yield ``"Invalid"``).
        - ``"Invalid"`` in all other cases (including non-``.zip`` names
          that are otherwise valid archives).
    """
    global manual_crs_attachment_zip_validity_status
    global manual_crs_attachment_extension_dict
    global manual_crs_file_name_status_dict
    
    if cr in manual_crs_attachment_zip_validity_status:
        zip_validity_status = manual_crs_attachment_zip_validity_status[cr]
        
        if zip_validity_status:
            if cr in manual_crs_attachment_extension_dict:
                file_extension_status = manual_crs_attachment_extension_dict[cr]
                
                if file_extension_status:
                    if cr in manual_crs_file_name_status_dict:
                        file_name_status = manual_crs_file_name_status_dict[cr]
                        if file_name_status:
                            return "Valid"
                        
                        else:
                            return "Invalid"
                    else:
                        return "Invalid"
                else:
                    return "Invalid"
            else:
                return "Invalid"
        else:
            return "Corrupt"
    else:
        return ""
    
    
def manual_dld_file_name_status_remarks_maker_func(cr: str) -> Literal["Valid", "Invalid", "Count Mismatch", ""]:
    """Summarize manual DLD inner-file checks for one CR.

    Args:
        cr: CR number.

    Returns:
        Literal["Valid", "Invalid", "Count Mismatch", ""]:
        - ``""`` if ``cr`` is not in ``manual_crs_file_content_status_dict``.
        - ``"Count Mismatch"`` if ``manual_crs_attachment_file_content_count_dict[cr]``
          is falsy.
        - ``"Valid"`` when ``manual_crs_file_content_status_dict[cr]`` is
          truthy, otherwise ``"Invalid"``.
    """
    global manual_crs_file_content_status_dict
    global manual_crs_attachment_file_content_count_dict
    
    if cr in manual_crs_file_content_status_dict:
        file_content_count_status = manual_crs_attachment_file_content_count_dict[cr]
        if file_content_count_status:
            file_content_status = manual_crs_file_content_status_dict[cr]
            
            if file_content_status:
                return "Valid"
            
            else:
                return "Invalid"
        
        else:
            return "Count Mismatch"
    else:
        return ""
    

def test_plan_attached_remarks_maker(cr: str) -> Literal["Valid", "Invalid"]:
    """Return summary status for BPMS test plan attachment presence.

    Args:
        cr: CR number.

    Returns:
        Literal["Valid", "Invalid"]: ``"Valid"`` only when ``cr`` exists in
        ``cr_itsm_details_dictionary`` and its ``"test_plan_details"``
        value equals ``"Available"``; otherwise ``"Invalid"``.
    """
    global cr_itsm_details_dictionary
    
    if cr in cr_itsm_details_dictionary:
        test_plan_attached = cr_itsm_details_dictionary[cr]["test_plan_details"]
        if test_plan_attached == "Available":
            return "Valid"
        else:
            return "Invalid"
    else:
        return "Invalid"
    
    
def backout_plan_attached_remarks_maker(cr: str) -> Literal["Valid", "Invalid"]:
    """Return summary status for BPMS backout plan attachment presence.

    Args:
        cr: CR number.

    Returns:
        Literal["Valid", "Invalid"]: ``"Valid"`` only when ``cr`` exists in
        ``cr_itsm_details_dictionary`` and its ``"backout_plan_details"``
        value equals ``"Available"``; otherwise ``"Invalid"``.
    """
    global cr_itsm_details_dictionary
    
    if cr in cr_itsm_details_dictionary:
        backout_plan_attached = cr_itsm_details_dictionary[cr]["backout_plan_details"]
        if backout_plan_attached == "Available":
            return "Valid"
        else:
            return "Invalid"
    else:
        return "Invalid"
    

def install_plan_attachment_name_remarks_maker(cr: str) -> AnyStr|Literal["Invalid"]:
    """Determine the ``Install Plan Attachment Name`` summary value.

    Args:
        cr: CR number.

    Returns:
        str: For manual CRs (in ``manual_crs``): the stored attachment name
        from ``manual_crs_attachment_dict[cr]``, or ``"File not Found"``
        when its stripped lowercase form is in ``tempna``, ``na``, empty,
        ``n/a``, ``none`` (and ``"Invalid"`` if key missing). For auto CRs
        (in ``auto_crs``): ``auto_crs_attachment_dict[cr]`` without a
        placeholder check, or ``"Invalid"`` if missing. Returns
        ``"Invalid"`` when ``cr`` is in neither list. (Note ``"File not Found"``
        is returned despite not appearing in the type annotation.)
    """
    global manual_crs, auto_crs
    global manual_crs_attachment_dict, auto_crs_attachment_dict
    
    if cr in manual_crs:
        if cr in manual_crs_attachment_dict:
            if str(manual_crs_attachment_dict[cr]).strip().lower() in ['tempna', 'na', '', 'n/a', 'none']:
                return "File not Found"
            else:
                return manual_crs_attachment_dict[cr]
        else:
            return "Invalid"
        
    elif cr in auto_crs:
        if cr in auto_crs_attachment_dict:
            return auto_crs_attachment_dict[cr]
        
        else:
            return "Invalid"
    
    else:
        return "Invalid"
    

def node_count_mismatch_checker(df: pd.DataFrame):
    """Compare planning ``Node Count`` with ITSM relationship node counts.

    Builds ``cr_to_node_count_dictionary`` (``Node Count`` via ``float``
    then ``int``) and sets global ``nodes_count_remarks_dictionary[cr]``
    to True iff ``cr`` is in ``cr_to_relationship_node_count_dictionary``
    and the two counts match (False otherwise).

    Args:
        df: DataFrame containing ``CR No`` and numeric ``Node Count``.

    Returns:
        None. Mutates ``nodes_count_remarks_dictionary``.

    Raises:
        ValueError / TypeError: On non-numeric ``Node Count`` values.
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
    """Return display label for a CR's node-count comparison.

    Args:
        cr: CR number key.

    Returns:
        str: ``"Valid"`` (True), ``"Invalid"`` (False), or
        ``"Cannot Determine"`` when ``cr`` is absent from the dictionary.
    """
    global nodes_count_remarks_dictionary
    
    if cr in nodes_count_remarks_dictionary:
        return "Valid" if nodes_count_remarks_dictionary[cr] else "Invalid"
    else:
        return "Cannot Determine"


# Column order of the per-region status workbook; also used to emit a
# header-only file for a selected region that has no CRs.
BPMS_SUMMARY_COLUMNS = [
    "CR No", "Circle", "Risk", "Activity Description", "Impact",
    "Test Plan Notes", "Node Details", "Node Count", "Node Count Remarks",
    "Install Plan Type", "Manual DLD Name Status", "Manual DLD File Name Status",
    "All Applicable Task Status", "Test Plan Attached", "Backout Plan Attached",
    "Inter-Domain Activity", "Inter-Domain KPI Required",
    "Inter-Domain Measuring KPIs", "Risk Remarks", "Install Plan Attachment Name",
]


def validation_summary_writer_and_planning_sheet_updater(filtered_df: pd.DataFrame, logs: list, date_: datetime, regions=None) -> list:
    """Write one status file per selected region, holding only that region's CRs.

    Iterates ``selected_region_names(regions) or [DEFAULT_REGION]`` and
    filters ``filtered_df`` to each region (case-insensitive stripped
    ``Region`` match when a ``Region`` column exists, otherwise all rows).

    For each region, resolves that region's planning workbook path
    (``PLANNING_SHEET_DOWNLOAD_FOLDER`` with ``task_date_label(4, date_)``
    plus ``PLANNING_SHEET_WORKBOOK_NAME``) and runs
    ``_validation_summary_writer_and_planning_sheet_updater_locked``
    inside ``file_lock(workbook_file_path)`` to serialise concurrent
    planning-sheet updates. Unlike task 2's wrapper, it does not copy a
    fallback planning workbook into missing region folders.

    Args:
        filtered_df: Qualifying BPMS CR rows for the run.
        logs: Mutable log list.
        date_: Night ``selected_date`` (used directly as folder date).
        regions: Selected regions iterable (None/empty -> ``all``).

    Returns:
        list: Accumulated ``logs`` list.

    Raises:
        Exception: File-lock timeout, missing planning workbook, or Excel
            write errors propagate.
    """
    region_list = selected_region_names(regions) or [DEFAULT_REGION]
    region_column = "Region" if "Region" in filtered_df.columns else None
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
        workbook_file_path = str(
            format_env_path(
                "PLANNING_SHEET_DOWNLOAD_FOLDER",
                task_date_label(4, date_),
                region,
            )
            / os.getenv("PLANNING_SHEET_WORKBOOK_NAME")
        )
        with file_lock(workbook_file_path):
            logs = _validation_summary_writer_and_planning_sheet_updater_locked(
                sub_df, logs, date_, region
            )
    return logs


def _validation_summary_writer_and_planning_sheet_updater_locked(filtered_df: pd.DataFrame, logs: list, date_: datetime, region=None) -> list:
    """Build, style and colorize one region's BPMS hygiene summary workbook.

    Called under ``file_lock(workbook_file_path)`` by
    ``validation_summary_writer_and_planning_sheet_updater``.

    Flow and side effects:
    - Computes summary path from ``BPMS_CR_HYGIENE_CHECKS_FILE`` with
      ``task_date_label(4, date_)`` and ``region`` (creating folders) and
      planning path from ``PLANNING_SHEET_DOWNLOAD_FOLDER``. Sheet name is
      ``"BPMS_CR_Hygiene_Checks"``.
    - Opens ``pd.ExcelWriter`` on the summary path before checking
      ``filtered_df.empty`` (append mode ``if_sheet_exists="replace"`` if
      the file exists; on ``zipfile.BadZipFile`` deletes the corrupt file
      and opens a fresh ``mode="w"`` writer).
    - Creates ``ExcelModifier`` on the planning ``Planning_Sheet`` when
      ``filtered_df`` is non-empty, else ``None``. Column lookups
      (``Activity Description``, ``Circle``, ``Risk``, ``Inter-Domain *``,
      ``Node Count``, ``CR No``) run unconditionally on ``filtered_df``.
    - For each loop index ``i`` (reading ``cr = filtered_df.iloc[i, cr_column]``
      rather than ``unique_crs[i]``, like task 2): builds all
      ``BPMS_SUMMARY_COLUMNS`` values, including ``Install Plan Type``
      (``"Manual"`` if in ``manual_crs``, ``"Automation"`` if in ``auto_crs``,
      else ``"Invalid"``), manual DLD remarks, task table status, plan
      attached remarks and inter-domain/risk remarks.
    - Writes ``Node Details``, ``Impact`` and ``Test Cases`` into the
      planning sheet via ``excel_modifier_obj`` and runs two ``Thread``s
      joined immediately (so serially executed in separate threads) for
      ``cr_details_update_func`` and ``cr_wise_status_modifier_update_func(cr,
      "Success")``. Exceptions raised inside those threads do NOT propagate
      through ``join()`` to this function.
    - Normalises NaN to ``"NA"`` and ``"TempNA"`` to ``""``, writes the
      DataFrame (header-only when empty) and closes the writer. Saves and
      styles the planning workbook via ``excel_modifier_obj.save()`` and
      ``workbook_styling(...)`` when present.
    - Calls ``validation_file_colorizer`` (imported from task 2) which
      checks columns present in ``BPMS_SUMMARY_COLUMNS`` (manual DLD checks
      run for ``Install Plan Type == "manual"``) and sets failing CRs'
      ``CRWiseStatus`` to ``"Unsuccess"``, then runs
      ``neo_excel_modifier_obj.normal_styler()`` which saves the summary
      workbook and preserves red data-cell fills.

    Args:
        filtered_df: Region-filtered CR rows for BPMS hygiene checks.
        logs: Mutable log list.
        date_: Night ``selected_date`` for folder labels.
        region: Region key used in summary/planning paths.

    Returns:
        list: ``logs`` with the summary saved-path message appended.

    Raises:
        KeyError: If required ``filtered_df`` or workbook columns are missing,
            or planning workbook/worksheet cannot be opened by ``ExcelModifier``.
        Exception: Excel I/O errors propagate (per-CR DB thread errors do not).
    """
    global manual_crs
    global auto_crs
    global cr_itsm_details_dictionary
    global work_details_cr_hygiene_dictionary
    global cr_to_circle_checker_dictionary
    global task_table_status_dict
    global nodes_count_remarks_dictionary
    global manual_crs_attachment_extension_dict
    global manual_crs_attachment_zip_validity_status
    global manual_crs_file_name_status_dict
    global manual_crs_attachment_file_content_count_dict
    global manual_crs_file_content_status_dict
    
    summary_excel_file_path = str(
        format_env_path("BPMS_CR_HYGIENE_CHECKS_FILE", task_date_label(4, date_), region)
    )
    os.makedirs(os.path.dirname(summary_excel_file_path), exist_ok=True)
    workbook_file_path = str(
        format_env_path(
            "PLANNING_SHEET_DOWNLOAD_FOLDER",
            task_date_label(4, date_),
            region,
        )
        / os.getenv("PLANNING_SHEET_WORKBOOK_NAME")
    )
    sheet_name = "BPMS_CR_Hygiene_Checks"
    df = pd.DataFrame()
    
    dictionary_for_df = defaultdict(list)

    # Open writer up front; delete and recreate when file is a corrupt zip.
    if os.path.exists(summary_excel_file_path):
        try:
            excel_file = pd.ExcelWriter(
                summary_excel_file_path,
                engine="openpyxl",
                mode="a",
                if_sheet_exists="replace",
            )
        except zipfile.BadZipFile:
            logs.append(f"Error: {summary_excel_file_path} is a bad zip file. Removing the file and creating a new one.")
            os.remove(summary_excel_file_path)
            
            excel_file = pd.ExcelWriter(
                summary_excel_file_path,
                engine="openpyxl",
                mode="w",
            )
        
    else:
        excel_file = pd.ExcelWriter(
            summary_excel_file_path, engine="openpyxl", mode="w"
        )
        
    if filtered_df.empty:
        excel_modifier_obj = None
    else:
        excel_modifier_obj = ExcelModifier(workbook_file_path, "Planning_Sheet", wrap_text=True)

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
        
        dictionary_for_df["Install Plan Type"].append(
            "Manual"
            if cr in manual_crs
            else 
            "Automation" 
            if cr in auto_crs
            else
            "Invalid"
        )
        
        dictionary_for_df["Manual DLD Name Status"].append(
            manual_dld_name_status_remarks_maker_func(cr)
        )
        
        dictionary_for_df["Manual DLD File Name Status"].append(
            manual_dld_file_name_status_remarks_maker_func(cr)
        )
        
        dictionary_for_df["All Applicable Task Status"].append(
            task_table_status_dict[cr] 
            if cr in task_table_status_dict
            else "Invalid"
        )
        
        # dictionary_for_df["Test Plan Attached"].append(
        #     "Yes" 
        #     if cr in work_details_cr_hygiene_dictionary and work_details_cr_hygiene_dictionary[cr]["Test_plan_availability"] 
        #     else "No"
        # )
        
        # dictionary_for_df["Backout Plan Attached"].append(
        #     "Yes" 
        #     if cr in work_details_cr_hygiene_dictionary and work_details_cr_hygiene_dictionary[cr]["Backout_plan_availability"] 
        #     else "No"
        # )
        
        dictionary_for_df["Test Plan Attached"].append(
            test_plan_attached_remarks_maker(cr)
        )
        
        dictionary_for_df["Backout Plan Attached"].append(
            backout_plan_attached_remarks_maker(cr)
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
        
        dictionary_for_df["Install Plan Attachment Name"].append(
            install_plan_attachment_name_remarks_maker(cr)
        )
        
        row, _ =excel_modifier_obj.get_cell_based_on_value("CR No", cr)
        excel_modifier_obj.value_adder("Node Details", value=dictionary_for_df["Node Details"][-1], row=row)
        
        excel_modifier_obj.value_adder("Impact", value=dictionary_for_df["Impact"][-1], row=row)
        excel_modifier_obj.value_adder("Test Cases", value=dictionary_for_df["Test Plan Notes"][-1], row=row)
        # Joined immediately: runs serially, and thread exceptions do not raise here.
        thread = Thread(target=cr_details_update_func, args=(
            cr, 
            dictionary_for_df["Node Details"][-1],
            dictionary_for_df["Impact"][-1],
            dictionary_for_df["Test Plan Notes"][-1],
            )
        )
        thread.start()
        thread.join()
        neo_thread = Thread(target=cr_wise_status_modifier_update_func, args=(cr, "Success"))
        neo_thread.start()
        neo_thread.join()
        i += 1
    
    df = pd.DataFrame(dictionary_for_df, columns=BPMS_SUMMARY_COLUMNS)
    df = df.where(pd.notna(df), "NA")
    df = df.replace(to_replace=r"(?i)^nan$", value='NA', regex=True)
    df = df.where(df != "TempNA", "")
    df.to_excel(excel_file, sheet_name=sheet_name, index=False)

    if excel_file:
        excel_file.close()
        del excel_file    

    neo_excel_modifier_obj = ExcelModifier(
        summary_excel_file_path, sheet_name, wrap_text=True
    )
    
    if excel_modifier_obj is not None:
        excel_modifier_obj.save()
        workbook_styling(
            str(
                format_env_path(
                    "PLANNING_SHEET_DOWNLOAD_FOLDER",
                    task_date_label(4, date_),
                    region,
                )
                / os.getenv("PLANNING_SHEET_WORKBOOK_NAME")
            )
        )
    
    
    logs = validation_file_colorizer(
        df, 
        neo_excel_modifier_obj,
        interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary,
        logs
    )

    # Saves summary workbook; leaves red data-cell fills intact.
    neo_excel_modifier_obj.normal_styler()
    
    logs.append(f"Summary Excel saved at {summary_excel_file_path}")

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
    """Execute Task 4 ("CR Hygiene Checks (BPMS)") end to end.

    Flow:
        1. Sets ``runtime["status"] = "Running"`` and ``download_ready = False``,
           clears password/OTP values/flags (keeping ``make_runtime`` Event
           objects), and resets most module-global queues, dicts and
           ``manual_crs`` for this run (module-level ``auto_crs`` is not
           reassigned here; the dashboard loads a fresh module per run via
           ``load_fresh_module`` so it starts empty).
        2. Parses ``selected_date`` into ``parsed_date``/``date_``, computes
           ``region_name = primary_region(regions)`` and
           ``selected_region_keys = selected_region_names(regions)`` from
           the incoming ``regions`` argument. Loads active
           ``SelectedDateTable`` rows for ``execution_date == parsed_date +
           timedelta(days=1)``; if none exist, deletes ALL rows from
           ``SelectedDateTable`` and bulk-creates from active
           ``MasterCRDatabase`` rows for that execution date inside a
           transaction on ``default``. Returns HTTP 400 ``JsonResponse``
           when no master rows exist either.
        3. Builds ``selected_data_df`` via ``selected_date_df_maker`` and
           filters to ``Planning Status == "planned"``, ``BPMS CR (Yes/No)
           == "yes"`` (via ``_norm_series``), ``CRWiseStatus`` rows whose
           ``CR_Hygiene_Checks`` is not ``"success"`` (via
           ``cr_wise_status_df_maker``), and ``selected_region_keys``
           when non-empty.
        4. Runs shared ``file_reader_and_checker`` (window 21:00 to next day
           06:00 on ``Scheduled Start Date+``; sets ``runtime["status"]``
           to ``"Performing pre-checks"`` then ``"Pre-checks completed"``).
           Problem CRs are filtered out of ``bpms_filtered_df``; the loop
           setting ``CR_Hygiene_Checks = "Failed"`` never executes because
           the helper returns an empty ``crs_with_problem`` array.
        5. When ``bpms_filtered_df`` is non-empty: sets
           ``runtime["status"] = "Running"``, fills ``Circle`` NaN with
           ``"TempNA"`` and ``Node Count`` NaN with 0, builds
           ``cr_to_circle_dict`` and ``cr_to_region_dict``, runs
           ``first_itsm_job_starter`` (plan/design downloads, headed
           Playwright, up to 5 workers) then ``second_itsm_job_starter``
           (relationships and task tables, then logout via
           ``pcm.session_breaker``), and ``cr_pre_hygiene_dictionary_maker``.
        6. Runs five checker ``Thread``s joined before proceeding:
           ``interdomain_kpi_activity_name_interdomain_kpi_required_check``,
           ``circle_checker``, ``node_count_mismatch_checker``,
           ``tasks_tables_checker`` and ``plan_files_cr_hygiene``. If
           ``manual_crs`` is non-empty, also runs
           ``manual_installed_files_checker`` on the manual CR subset
           (joined thread).
        7. Calls ``validation_summary_writer_and_planning_sheet_updater``
           for ``selected_region_keys`` to write per-region summary files,
           update planning workbooks and persist DB status/details.

    Runtime status values:
        ``"Running"`` at start and before ITSM work; ``"Performing pre-checks"``
        and ``"Pre-checks completed"`` during pre-checks; status and
        ``password_required``/``otp_required`` flags also updated by
        ``pcm.session_maker``/``itsm_logger`` during ITSM login. On uncaught
        exception ``views._runner`` catches it and sets
        ``runtime["status"] = "Failed"`` (task body itself does not catch).
        On normal return ``views._runner`` sets ``runtime["status"]`` from
        the returned dict (``"Completed"``).

    Playwright / ITSM usage:
        No ``pcm.itsm_account_lock`` is used here; each pass creates up to
        5 concurrent worker browsers sharing one storage-state JSON file
        from ``pcm.get_itsm_session_file_path(runtime)``. Pass 1 logs in
        via ``pcm.session_maker`` and leaves the session open; pass 2
        reuses the storage-state file if present and logs out via
        ``pcm.session_breaker(runtime=runtime)``. Plan downloads handle
        modal prompts/retries via ``pcm.call_with_modal_ack``.

    File writes:
        Creates ``<HOST_DOWNLOAD_FOLDER>/<dd-Mon-yy>/BPMS_CR_Hygiene_Checks/
        <region>/BPMS_CR_Hygiene_Checks_<region>.xlsx`` (sheet
        ``BPMS_CR_Hygiene_Checks``), updates each region's
        ``Standard_Planning_Sheet.xlsx`` under ``file_lock``, and stores
        downloaded plans/designs in per-CR folders inside the CR's region
        folder. Writes happen only when ``bpms_filtered_df`` is non-empty.

    Args:
        request: Django request (unused inside; accepted for interface).
        task: Task metadata dict with ``name``.
        runtime: Mutable per-run runtime dict.
        GLOBAL_LOGS: Log list (defaults to ``[]``).
        timestamp_fn: Timestamp callable (defaults to ``_timestamp``).
        selected_date: Night date string parsed by ``dateutil``.
        user_email: ITSM login account email.
        user_name: Accepted for signature parity; unused.
        regions: Selected regions iterable (``None`` yields empty
            ``selected_region_keys`` and primary region ``"all"``).

    Returns:
        JsonResponse | dict:
        - HTTP 400 ``JsonResponse({"ok": False, "message": "No CR found for the selected date."})``
          when no master CRs exist for ``selected_date + 1`` day. Note
          ``views._runner`` treats non-dict returns as
          ``{"status": "Completed", "download_ready": False}``.
        - Otherwise dict with ``status="Completed"``,
          ``message=f"{task['name']} completed successfully."``,
          ``download_ready=True``, ``download_name`` set to the summary
          path for ``primary_region(regions)`` (``views._runner`` keeps
          this path unchanged for task 4 via ``publish_region_output``),
          and ``counts={}``. ``download_ready`` is True on normal exit even
          when ``bpms_filtered_df`` became empty and no summary was written.

    Raises:
        CustomException: From ``cr_pre_hygiene_dictionary_maker`` on queue
            length mismatch.
        Exception: Propagates session/login, worker future, planning sheet
            or summary workbook errors to the caller.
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
    global manual_crs
    global manual_crs_attachment_dict
    global auto_crs_attachment_dict
    global cr_to_circle_dict
    global text_contents
    global tasks_queue
    global queue_
    global task_table_status_dict
    global manual_crs_file_name_status_dict
    global manual_crs_file_content_status_dict
    global manual_crs_attachment_extension_dict
    global manual_crs_attachment_zip_validity_status
    global manual_crs_attachment_file_content_count_dict
    global cr_to_region_dict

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

    text_contents = None
    manual_crs_attachment_dict = defaultdict(str)
    auto_crs_attachment_dict = defaultdict(str)
    manual_crs = []

    relationship_nodes_queue = Queue()
    work_detail_queue = Queue()
    glogs=Queue()

    tasks_queue = Queue()
    queue_ = Queue()
    cr_itsm_details_dictionary = defaultdict(dict)
    work_details_cr_hygiene_dictionary = defaultdict(dict)
    task_table_status_dict = defaultdict(str)
    cr_to_relationship_node_count_dictionary = defaultdict(int)
    cr_to_circle_checker_dictionary = defaultdict(bool)
    manual_crs_file_name_status_dict = defaultdict(bool)
    manual_crs_attachment_zip_validity_status = defaultdict(bool)
    manual_crs_file_content_status_dict = defaultdict(bool)
    manual_crs_attachment_extension_dict = defaultdict(bool)
    manual_crs_attachment_file_content_count_dict = defaultdict(bool)
    interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary = defaultdict(dict)

    playwright = None
    browser=None
    context = None
    page = None

    parsed_date = dp.parse(selected_date)
    date_ = parsed_date
    region_name = primary_region(regions)
    selected_region_keys = selected_region_names(regions)

    if regions is not None:
        regions = [str(region).upper() for region in regions]

    else:
        regions = ["NORTH", "SOUTH", "EAST", "WEST"]

    selected_data_df = pd.DataFrame()

    selected_date_data = SelectedDateTable.objects.filter(execution_date=parsed_date + timedelta(days=1), is_active=True).values(*settings.SELECTED_DATE_TABLE_FIELDS)
    
    # print(list(selected_date_data))
    
    if selected_date_data:
        selected_data_df = selected_date_df_maker(selected_date_data)
    
    else:
        # print("Line No. 793")
        # Clears all SelectedDateTable rows before rebuilding for this date.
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
    cr_wise_status_df["CR_Hygiene_Checks"].fillna("", inplace=True)
    cr_wise_status_df = cr_wise_status_df.loc[
        cr_wise_status_df["CR_Hygiene_Checks"].astype(str).str.lower().str.strip() != 'success'
    ]

    # selected_data_df = selected_data_df.loc[
    #     (
    #         (
    #             selected_data_df["Planning Status"].astype(str).str.strip().astype(str).str.lower() == 'planned'
    #         )
    #         & 
    #         (
    #             selected_data_df["BPMS CR (Yes/No)"].astype(str).str.strip().astype(str).str.lower() == 'yes'
    #         )
    #     )
    # ]

    planning_status_norm = _norm_series(selected_data_df["Planning Status"])
    bpms_cr_norm = _norm_series(selected_data_df["BPMS CR (Yes/No)"])

    selected_data_df = selected_data_df.loc[
        planning_status_norm.eq("planned") & bpms_cr_norm.eq("yes")
    ]

    to_be_filter_crs = list(cr_wise_status_df["cr_no"].astype(str).str.strip().unique())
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

    bpms_filtered_df, crs_with_problem, GLOBAL_LOGS = file_reader_and_checker(selected_data_df, runtime, GLOBAL_LOGS, parsed_date)
    
    if len(crs_with_problem) > 0:
        for cr in crs_with_problem:
            cr_wise_status_modifier_update_func(cr, "Failed")
    
    if bpms_filtered_df.shape[0] > 0:
        runtime["status"] = "Running"

        bpms_filtered_df["Circle"] = bpms_filtered_df["Circle"].fillna("TempNA")
        bpms_filtered_df["Node Count"] = bpms_filtered_df["Node Count"].fillna(0)

        cr_to_circle_dict = dict(
            zip(
                bpms_filtered_df["CR No"].astype(str),
                bpms_filtered_df["Circle"].astype(str)
            )
        )

        cr_to_region_dict = dict(
            zip(
                bpms_filtered_df["CR No"].astype(str),
                bpms_filtered_df["Region"].astype(str)
            )
        )

        GLOBAL_LOGS.append("Logging to ITSM to perform ITSM Checks for BPMS CRs...")

        GLOBAL_LOGS=first_itsm_job_starter(
            bpms_filtered_df,
            GLOBAL_LOGS,
            task,
            runtime,
            timestamp_fn,
            user_email,
            date_
        )  
            
        GLOBAL_LOGS=second_itsm_job_starter(
            bpms_filtered_df,
            GLOBAL_LOGS,
            task,
            runtime,
            timestamp_fn,
            user_email,
            date_
        )
        cr_pre_hygiene_dictionary_maker()
        
        inter_domain_checks_thread = Thread(
            target=interdomain_kpi_activity_name_interdomain_kpi_required_check,
            args=(bpms_filtered_df,)
        )
        inter_domain_checks_thread.start()
            
        circle_checker_thread = Thread(
            target=circle_checker,
            args=(bpms_filtered_df,)
        )

        circle_checker_thread.start()            

        node_count_mismatch_thread = Thread(
            target= node_count_mismatch_checker,
            args=(bpms_filtered_df,)
        )

        node_count_mismatch_thread.start()
        
        tasks_table_checker_thread = Thread(
            target= tasks_tables_checker,
            args=(bpms_filtered_df, )
        )
        tasks_table_checker_thread.start()
        
        plan_files_cr_hygiene_thread = Thread(
            target=plan_files_cr_hygiene,
        )
        
        plan_files_cr_hygiene_thread.start()
        
        
        inter_domain_checks_thread.join()
        circle_checker_thread.join()
        node_count_mismatch_thread.join()
        tasks_table_checker_thread.join()
        plan_files_cr_hygiene_thread.join()
        
        if manual_crs:
            manual_installed_file_checker_thread = Thread(
                target=manual_installed_files_checker,
                args=(bpms_filtered_df[bpms_filtered_df['CR No'].astype(str).str.strip().isin(manual_crs)], date_)
            )
            manual_installed_file_checker_thread.start()
            manual_installed_file_checker_thread.join()
        
        GLOBAL_LOGS = validation_summary_writer_and_planning_sheet_updater(
            bpms_filtered_df, GLOBAL_LOGS, date_, selected_region_keys
        )
    
    return {
        "status": "Completed",
        "message": f"{task['name']} completed successfully.",
        "download_ready": True,
        "download_name": str(
            format_env_path("BPMS_CR_HYGIENE_CHECKS_FILE", task_date_label(4, parsed_date), region_name)
        ),
        "counts": {},
    }
