"""Install/Test Plan Downloads automation (task 3, ``Install/Test Plan Downloads``).

Downloads Install Plan, Backout Plan and Test Plan attachments from ITSM (BMC
Remedy) for planned CRs of the selected night that have not yet succeeded in
``CRWiseStatus.Install_Test_Plan_Downloads``, organised under each CR's own
region folder. ``zip_maker`` is a standalone archiving helper and is never
called by ``run_task``: ``run_task`` produces a directory tree and the
dashboard Download endpoint builds the consolidated zip on demand.

Inputs:
    ``selected_date`` (night date; CR execution date queried as
    ``selected_date + 1 day``), ``regions`` (selected region keys), active
    ``SelectedDateTable`` rows (rebuilt from ``MasterCRDatabase`` when absent
    for that execution date), ``CRWiseStatus`` rows, and ``Planning Status``
    equal to ``"planned"``. ITSM login uses ``pcm.session_maker`` (password/OTP
    entered through ``runtime`` events) and writes a per-run storage-state file
    from ``pcm.get_itsm_session_file_path(runtime)`` (falling back to
    ``ITSM_SESSION_FILE`` inside workers only when no session path is passed;
    ``run_download_tasks`` always passes the per-run path).

Outputs (files written):
    Plan attachments downloaded beneath ``PLAN_FILES_DOWNLOAD_FOLDER``
    (``HOST_DOWNLOAD_FOLDER/<dd-Mon-yy>/Plan_Files_Download/<region>/``) into
    ``<CR No>_<Circle>/Install Plans``, ``Backout Plans`` and ``Test Plans``
    subfolders (subfolders are created inside the ``pcm`` downloader helpers).
    Every key in ``selected_region_names(regions)`` gets its folder created up
    front. No zip or Excel report is written by ``run_task``. The ITSM session
    JSON is written on login and deleted on ``session_breaker`` teardown.

Side effects:
    Updates ``CRWiseStatus.Install_Test_Plan_Downloads`` to ``"Success"`` (for
    every CR processed without a per-CR exception, even when plans are
    ``"Not Available"``) or ``"Failed"`` on the ``default`` database. When
    ``SelectedDateTable`` has no active rows for the execution date, deletes
    ALL rows of ``SelectedDateTable`` and bulk-inserts active
    ``MasterCRDatabase`` rows. Launches up to 5 headed Chromium threads against
    ITSM (auto-accepting JS dialogs, acknowledging modal iframes via
    ``pcm.call_with_modal_ack``), logs out of ITSM and deletes the session
    storage file via ``pcm.session_breaker`` (when worker futures succeed).
    Enqueues per-CR availability lists on module-level ``queue_`` (never drained
    in this flow), collects worker logs on ``glogs`` and mutates ``runtime``
    and ``GLOBAL_LOGS``. Module globals are private per run because the task
    runner loads a fresh module copy.
"""

import os
import shutil
import traceback
import pandas as pd
import dateutil.parser as dp
import dashboard.task_modules.dependencies.batch_methods as bm
import dashboard.task_modules.dependencies.playwright_common_methods_ as pcm
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from django.http import JsonResponse
from django.conf import settings
from django.core.management import call_command
from django.db import transaction
from playwright.sync_api import sync_playwright, Page
from typing import AnyStr, List, Callable, Dict, Any, Optional
from threading import Event, Thread
from datetime import datetime, timedelta
from queue import Queue
from concurrent.futures import ThreadPoolExecutor
from dashboard.views import _make_serializable, _timestamp
from dashboard.models import MasterCRDatabase, SelectedDateTable, CRWiseStatus
from dashboard.task_modules.dependencies.extra_dependencies import selected_date_df_maker
from dashboard.task_modules.dependencies.extra_dependencies import cr_wise_status_df_maker, _norm_series
from dashboard.utils.region_paths import (
    format_env_path,
    primary_region,
    selected_region_names,
    task_date_label,
)


queue_ = Queue()
glogs = Queue()



def cr_wise_status_modifier_update_func(
    cr: str,
    status: str = "Success"
):
    """Update ``CRWiseStatus.Install_Test_Plan_Downloads`` for one active CR.

    Locks the active ``CRWiseStatus`` row (``cr_no=cr, is_active=True``) with
    ``select_for_update`` inside a ``default`` database transaction, sets
    ``Install_Test_Plan_Downloads`` to ``status`` and saves. Replica sync hook is
    commented out. Designed to be run in a short-lived joined ``Thread``.

    Args:
        cr: CR number matching ``CRWiseStatus.cr_no``.
        status: New status string (default ``"Success"``; callers pass ``"Failed"``).

    Returns:
        None.

    Raises:
        CRWiseStatus.DoesNotExist: If no active row exists for ``cr`` (when run in a
            worker ``Thread`` this is not propagated to the joining thread).
    """
    with transaction.atomic(using='default'):
        cr_wise_status = CRWiseStatus.objects.using('default').select_for_update().get(cr_no=cr, is_active=True)
        cr_wise_status.Install_Test_Plan_Downloads = status
        cr_wise_status.save()
        # transaction.on_commit(lambda: sync_replica_task(), using='default')


# def sync_replica_task():
#     # self.update_state(state='RUNNING')
#     # sync_id = self.request.id
#     try:
#         call_command('sync_replica')
#         # cache.set(f'replica_sync_{sync_id}_status', 'complete', None)
#     except Exception as e:
#         # cache.set(f'replica_sync_{sync_id}_status', 'failed', None)
#         raise


def zip_maker(folder: str, logs: list, file_name: str):
    """Create a zip archive of ``folder`` at ``file_name``, replacing any old zip.

    If ``file_name`` already exists, makes it writable (``os.chmod`` ``0o777``)
    and deletes it (``os.remove`` with ``Path.unlink(missing_ok=True)`` fallback).
    First tries ``shutil.make_archive``; on any exception falls back to writing a
    ``ZipFile`` with ``ZIP_DEFLATED`` that walks ``folder`` and writes explicit
    directory entries (preserving empty folders) plus files, all with paths
    relative to ``os.path.dirname(folder)`` (so entries sit under the top-level
    folder name). Logs start and success messages.

    Standalone helper: not invoked by ``run_task`` or ``plan_files_downloader``
    (the dashboard's Download endpoint archives task 3 region folders itself).

    Args:
        folder: Directory tree to archive.
        logs: Log list appended in place.
        file_name: Destination zip path (``shutil`` variant strips ``.zip`` via
            ``str.replace('.zip', '')`` when deriving the archive base name).

    Returns:
        list: The same ``logs`` list.

    Raises:
        Exception: Errors deleting an existing zip or any failure of the fallback
            ``ZipFile`` walk propagate (the inner ``except`` re-raises immediately).
    """
    logs.append(f"Zipping {os.path.basename(folder)}")

    if os.path.exists(file_name):
        try:
            os.chmod(file_name, 0o777)
            os.remove(file_name)
        except:
            Path(file_name).unlink(missing_ok=True)
    try:
        shutil.make_archive(file_name.replace('.zip', ''), 'zip', folder)
        logs.append(f"{os.path.basename(folder)} zipped to {os.path.basename(file_name)}")
    except:
        # Fallback walk writes explicit directory entries so empty folders survive zipping.
        exception_raised = False
        try:
            with ZipFile(file_name, 'w', ZIP_DEFLATED) as zipf:
                for root, dirs, files in os.walk(folder):
        
                    # 1. Process and add all subfolders (including completely empty ones)
                    for d in dirs:
                        dir_path = os.path.join(root, d)
                        
                        # Create a relative path to keep the directory structure clean
                        rel_dir_path = os.path.relpath(dir_path, start=os.path.dirname(folder))
                        
                        # The trailing '/' ensures the ZIP utility creates a folder entry
                        zipf.write(dir_path, arcname=rel_dir_path + '/')

                    # 2. Process and add all files within those folders
                    for file in files:
                        full_path = os.path.join(root, file)
                        relative_path = os.path.relpath(full_path, start=os.path.dirname(folder))
                        zipf.write(full_path, arcname=relative_path)
                logs.append(f"{os.path.basename(folder)} zipped to {os.path.basename(file_name)}")
        except:
            exception_raised = True
            raise
        
        # Unreachable on fallback failure: the inner except block re-raises first.
        if exception_raised:
            logs.append(f"Failed to zip {os.path.basename(folder)} to {os.path.basename(file_name)}")
            
    return logs


def page_tasks(
    batch_number,
    cr_batch: List[str],
    cr_to_circle_dict: Dict[str, str],
    cr_to_region_dict: Dict[str, str],
    date_: datetime,
    session_file: Optional[str] = None,
):
    """Worker: download Install, Backout and Test plans for one batch of CRs.

    Opens a headed Chromium browser (``headless=False``) via Playwright sync API
    with executable ``pcm.get_browser()`` and a context using ``storage_state``
    from ``session_file`` or ``ITSM_SESSION_FILE``. Opens an ITSM page with
    ``pcm.new_page_opener`` and auto-accepts all browser dialogs. For each CR in
    ``cr_batch``:

    * Creates ``cr_folder`` from ``PLAN_FILES_DOWNLOAD_FOLDER`` using
      ``task_date_label(3, date_)`` (``%d-%b-%y``) and ``cr_to_region_dict[cr]``
      (default ``"all"``), so each CR's downloads land under its own region.
    * Searches via ``pcm.search_for_cr`` and polls the work-detail table header
      locator until its text is not ``"Table has Not been Loaded"`` (locator
      exceptions ``continue`` immediately with no sleep), waits for DOM/load and
      fixed 1s delays, and reads the table with ``pcm.work_detail_table_reader``.
    * Coerces ``Files`` with ``pd.to_numeric(..., errors="coerce").fillna(0).astype(int)``
      and fills remaining NA cells with ``"TempNA"``. Checks the first row matching
      exact ``Type`` values ``"Install Plan"``, ``"Backout Plan"`` and ``"Test Plan"``
      for ``Files > 0``.
    * When present, downloads via ``pcm.install_plan_downloader`` (with
      ``need_install_plan=True``), ``pcm.backout_plan_downloader`` and
      ``pcm.test_plan_downloader`` wrapped in ``pcm.call_with_modal_ack(...,
      max_retries=2)``, threading ``token_for_locking`` through all three calls.
      Missing plan types keep ``["Not Available", "Not Available"]``.
    * Puts ``(cr, install_list, backout_list, test_list)`` on module-level
      ``queue_`` and runs ``cr_wise_status_modifier_update_func(cr, "Success")``
      in a joined thread (status marks processing completion, not plan presence).
      Any per-CR exception instead runs the updater with ``"Failed"`` and continues.

    Outer batch exceptions after page setup hit ``logs.append(a, b)`` which itself
    raises ``TypeError`` (two positional arguments to list.append) before the
    bare ``raise``; ``future.result()`` in the caller therefore surfaces
    ``TypeError`` (or setup exceptions). ``finally`` pushes serializable ``logs``
    to ``glogs``, closes page and context, stops Playwright and sets ``stop_event``.

    Args:
        batch_number: Batch index used for log labels (note ``batch_dict`` keys in
            the caller are zero-based ``batch_0``, etc.).
        cr_batch: CR numbers in this worker's batch.
        cr_to_circle_dict: CR -> circle mapping (indexed directly for downloads).
        cr_to_region_dict: CR -> region mapping for download folder placement.
        date_: Night date used for the folder date label and downloader arguments.
        session_file: Per-run ITSM storage-state JSON path.

    Returns:
        None: Results go to ``queue_``, ``glogs`` and ``CRWiseStatus``.
    """
    global glogs
    stop_event = Event()
    with sync_playwright() as thread_playwright_instance:
        browser = thread_playwright_instance.chromium.launch(
            headless=False,
            executable_path=pcm.get_browser(),
            timeout=15000,
        )
        logs = []
        thread_context = browser.new_context(
            storage_state=session_file or os.getenv("ITSM_SESSION_FILE")
        )
        page, logs = pcm.new_page_opener(thread_context, logs)
        page.on("dialog", lambda d: d.accept())
        
        try:
            if (thread_context is not None) and (page is not None):
                logs.append(f"Batch {batch_number} started")

                token_for_locking = True

                i = 0
                while i < len(cr_batch):
                    cr = cr_batch[i]
                    try:
                        # Each CR's plans go under the CR's own region folder.
                        cr_folder = str(
                            format_env_path(
                                "PLAN_FILES_DOWNLOAD_FOLDER",
                                task_date_label(3, date_),
                                cr_to_region_dict.get(cr, "all"),
                            )
                        )
                        os.makedirs(cr_folder, exist_ok=True)
                        cr_work_table = None
                        # print(cr)
                        logs = pcm.search_for_cr(page, cr, logs)

                        wait_var = True
                        # Waiting for the table to load
                        # Poll until the work-detail table loads; locator errors retry immediately.
                        while wait_var:
                            try:
                                if (
                                    page.locator(
                                        "//div[@class='PageBody pbChrome']/div[@id='WIN_3_301389923']/div[@class='TableHdr']/table[@class='TableHdr']/tbody/tr/td[@class='TableHdrL']"
                                    ).text_content()
                                    == "Table has Not been Loaded"
                                ):
                                    page.wait_for_timeout(1000)
                                else:
                                    wait_var = False
                            except:
                                continue
                    
                        page.wait_for_load_state("domcontentloaded")
                        # page.wait_for_load_state('networkidle')
                        page.wait_for_timeout(1000)

                        page.wait_for_load_state("domcontentloaded")
                        # page.wait_for_load_state('networkidle')
                        page.wait_for_timeout(1000)

                        _, cr_work_table = pcm.work_detail_table_reader(page, cr)
                            
                        # cr_work_table["Files"] = cr_work_table["Files"].apply(lambda x: int(x) if pd.notna(x) else 0)
                        # Coerce non-numeric attachment counts to 0 so `Files > 0` comparisons are safe.
                        cr_work_table["Files"] = pd.to_numeric(cr_work_table["Files"], errors="coerce").fillna(0).astype(int)
                        cr_work_table = cr_work_table.where(pd.notna(cr_work_table), "TempNA")
                        
                        install_plan_found = False
                        
                        install_plan_attached_to_cr = ["Not Available", "Not Available"]
                        
                        install_plan_df = cr_work_table[
                            (cr_work_table['Type'].astype(str).str.strip() == 'Install Plan')
                            ]

                        if not install_plan_df.empty:
                            install_plan_found = True if install_plan_df.iloc[0]['Files'] > 0 else False

                        if install_plan_found:
                            # Modal-aware wrapper threads token_for_locking through to later downloaders.
                            install_plan_attached_to_cr, token_for_locking, logs = (
                                pcm.call_with_modal_ack(
                                    pcm.install_plan_downloader,
                                    page,
                                    cr_folder,
                                    cr,
                                    cr_to_circle_dict[cr],
                                    True,
                                    token_for_locking,
                                    date_,
                                    logs,
                                    max_retries=2,
                                )
                            )
                            
                        backout_plan_found = False
                        
                        backout_plan_df = cr_work_table[
                            (cr_work_table['Type'].astype(str).str.strip() == 'Backout Plan')
                            ]

                        if not backout_plan_df.empty:
                            backout_plan_found = True if backout_plan_df.iloc[0]['Files'] > 0 else False
                        
                        backout_plan_availability_list = ["Not Available", "Not Available"]
                        if backout_plan_found:
                            # ---Backout plan (may trigger modal) ---
                            backout_plan_availability_list, token_for_locking, logs = (
                                pcm.call_with_modal_ack(
                                    pcm.backout_plan_downloader,
                                    page,
                                    cr_folder,
                                    cr,
                                    cr_to_circle_dict[cr],
                                    token_for_locking,
                                    date_,
                                    logs,
                                    max_retries=2,
                                )
                            )
                            
                        test_plan_found = False
                        
                        test_plan_df = cr_work_table[
                            (cr_work_table['Type'].astype(str).str.strip() == 'Test Plan')
                            ]
                        
                        if not test_plan_df.empty:
                            test_plan_found = True if test_plan_df.iloc[0]['Files'] > 0 else False

                        test_plan_availability_list = ["Not Available", "Not Available"]
                        if test_plan_found:
                            # --- Test plan (may trigger modal) ---
                            test_plan_availability_list, token_for_locking, logs = (
                                pcm.call_with_modal_ack(
                                    pcm.test_plan_downloader,
                                    page,
                                    cr_folder,
                                    cr,
                                    cr_to_circle_dict[cr],
                                    token_for_locking,
                                    date_,
                                    logs,
                                    max_retries=2,
                                )
                            )
                        
                        
                        # Queue is always truthy and is never drained by run_task; DB status below is used.
                        if queue_:
                            queue_.put(
                                (
                                    cr,
                                    install_plan_attached_to_cr,
                                    backout_plan_availability_list,
                                    test_plan_availability_list,
                                )
                            )

                        # "Success" records that processing completed even when plans were "Not Available".
                        thread = Thread(target=cr_wise_status_modifier_update_func, args=(
                            cr,
                            "Success"
                        ))
                        thread.start()
                        thread.join()

                    except:
                        thread = Thread(target=cr_wise_status_modifier_update_func, args=(
                            cr,
                            "Failed"
                        ))
                        thread.start()
                        thread.join()
                    i += 1
        
        except Exception as e:
            logs.append(
                f"Exception Occurred ({e.__class__.__name__})",
                f"{traceback.format_exc()}\n\n{e}",
            )
            raise

        finally:
            if glogs:
                for element in logs:
                    glogs.put(
                        _make_serializable(element)
                    )

            if page:
                page.close()

            if thread_context:
                thread_context.close()

            if thread_playwright_instance:
                thread_playwright_instance.stop()
                # keyboard.press_and_release("ctrl+c")
                del thread_playwright_instance

            # print(f"Batch {batch_number} finished and thread closing.")
            # 🔑 signal background threads to stop
            stop_event.set()


def run_download_tasks(
    batches: List[List[str|AnyStr]],
    cr_to_circle_dict: Dict[AnyStr, AnyStr],
    cr_to_region_dict: Dict[AnyStr, AnyStr],
    logs: List[AnyStr],
    user_email: AnyStr,
    runtime: Dict[Any, Any],
    task: Dict[Any, Any],
    timestamp_fn: Callable,
    date_: datetime
):
    """Establish ITSM session, run download batches concurrently and log out.

    Gets ``session_file = pcm.get_itsm_session_file_path(runtime)`` and loops
    ``pcm.session_maker(logs, task, False, runtime, timestamp_fn, user_email)``
    until it returns ``session_created=True`` (no sleep between retries; login
    drives password/OTP prompts via ``runtime``). When ``batches`` is truthy,
    submits every batch to ``ThreadPoolExecutor(max_workers=5)`` as
    ``page_tasks(i, batch, ...)`` and calls ``future.result()`` for each future.
    After all futures succeed, calls ``pcm.session_breaker(runtime=runtime)``
    (ITSM logout and session file deletion, swallowing its own errors) and drains
    ``glogs`` into ``logs``.

    Args:
        batches: List of CR-number batches (may be None/empty).
        cr_to_circle_dict: CR -> circle lookup forwarded to workers.
        cr_to_region_dict: CR -> region lookup forwarded to workers.
        logs: Log list extended and returned.
        user_email: User email forwarded to ``pcm.session_maker``.
        runtime: Runtime dict for ITSM login handshakes and session file paths.
        task: Task dict forwarded to ``pcm.session_maker``.
        timestamp_fn: Timestamp callable forwarded to ``pcm.session_maker``.
        date_: Night date forwarded to ``page_tasks``.

    Returns:
        list: The ``logs`` list with worker log entries appended.

    Raises:
        Exception: Propagates ``pcm.session_maker`` failures or unhandled worker
            exceptions from ``future.result()``. When a future raises, the loop
            exits before ``pcm.session_breaker`` runs, leaving session cleanup to
            a later run / timeout.
    """
    global glogs

    session_created = False
    session_file = pcm.get_itsm_session_file_path(runtime)
    # Retry ITSM login until session_maker reports success (password/OTP via runtime).
    while not session_created:
        session_created, logs = pcm.session_maker(
            logs,
            task,
            False,
            runtime,
            timestamp_fn,
            user_email
        )
    if batches:
        batch_dict = {
            f"batch_{i}": batches[i] for i in range(len(batches))
        }

        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [
                executor.submit(
                    page_tasks,
                    i,
                    batch_dict[f"batch_{i}"],
                    cr_to_circle_dict,
                    cr_to_region_dict,
                    date_,
                    session_file,
                )
                for i, batch in enumerate(batches)
            ]
        for future in futures:
                future.result()

    # Reached only when every worker future succeeded above.
    pcm.session_breaker(runtime=runtime)

    if glogs:
        while not glogs.empty():
            logs.append(glogs.get())

    return logs


def plan_files_downloader(
    unique_crs: List[str], 
    cr_to_circle_dict: Dict[str, str],
    cr_to_region_dict: Dict[str, str],
    logs: List[str], 
    user_email: AnyStr,
    runtime: Dict[Any, Any],
    task: Dict[Any, Any],
    timestamp_fn: Callable,
    date_: datetime
) -> List[str]:
    """Batch CR numbers and run the ITSM plan download workers.

    Asserts ``unique_crs`` is a list and calls ``bm.main_method(unique_crs, logs)``
    (which splits lists into batches of 10 and returns ``(False, None, logs)``
    for an empty list). Logs batch creation success and count when True. Calls
    ``run_download_tasks(batches, ...)`` unconditionally: even when ``batches``
    is ``None`` or empty, ITSM login and ``session_breaker`` still execute.

    Args:
        unique_crs: Unique CR numbers to download plans for.
        cr_to_circle_dict: CR -> circle mapping.
        cr_to_region_dict: CR -> region mapping.
        logs: Log list extended and returned.
        user_email: User email for ITSM login.
        runtime: Runtime dict for login/session handling.
        task: Task dict passed to ``pcm.session_maker``.
        timestamp_fn: Timestamp callable for login logging.
        date_: Night date for download folder labels.

    Returns:
        List[str]: Log list returned by ``run_download_tasks`` (may contain tuples
        if propagated from helpers, though entries appended here are strings).

    Raises:
        AssertionError: If ``unique_crs`` is not a ``list``.
        Exception: Login or worker errors propagated from ``run_download_tasks``.
    """
    assert isinstance(unique_crs, list)
    # print(f"{unique_crs = }")
    batch_creation_status, batches,logs = bm.main_method(unique_crs, logs)

    if batch_creation_status:
        logs.append("Batch creation successful")

    if batch_creation_status:
        number_of_batches = len(batches)
        logs.append(f"Got {number_of_batches} batches and now downloading the backout plans and install plans in batches")

    # Runs even for None/empty batches, so ITSM login/teardown still execute.
    logs = run_download_tasks(batches, cr_to_circle_dict, cr_to_region_dict, logs, user_email, runtime, task, timestamp_fn, date_)
    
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
    """Entry point for task 3 (``Install/Test Plan Downloads``) run by ``start_task``.

    Full flow:
        1. Replaces module-level ``queue_`` and ``glogs`` with fresh ``Queue()``
           instances, sets ``runtime["status"] = "Running"`` and
           ``download_ready = False``, and clears password/OTP values without
           replacing the ``Event`` objects created by ``make_runtime()``.
        2. Parses ``selected_date`` via ``dp.parse`` (night date; execution date
           queried as ``parsed_date + timedelta(days=1)``). Computes
           ``region_name = primary_region(regions)`` and ``selected_region_keys =
           selected_region_names(regions)`` before reassigning local ``regions``
           to an upper-case list (or ``["NORTH", "SOUTH", "EAST", "WEST"]`` when
           ``regions is None``); that reassigned ``regions`` variable is not used
           afterwards.
        3. Loads active ``SelectedDateTable`` rows for the execution date via
           ``selected_date_df_maker``. When none exist, deletes ALL
           ``SelectedDateTable`` rows and bulk-creates active ``MasterCRDatabase``
           rows for that execution date in one transaction; returns an HTTP 400
           ``JsonResponse`` when master has no rows.
        4. Builds ``cr_wise_status_df_maker(parsed_date)`` filtered to
           ``Install_Test_Plan_Downloads != "success"`` and keeps planning rows
           with ``_norm_series("Planning Status") == "planned"``, CR numbers in
           that non-succeeded status set, non-blank CR numbers not in
           ``tempna``/``nan``/``na``, and ``Region`` in ``selected_region_keys``
           (when ``selected_region_keys`` is non-empty). Derives ``unique_crs``
           and CR -> ``Circle`` / ``Region`` dictionaries.
        5. Pre-creates ``PLAN_FILES_DOWNLOAD_FOLDER`` directories for each
           ``selected_region_keys`` entry, then runs ``plan_files_downloader`` ->
           ``run_download_tasks`` -> ``page_tasks``.

    Playwright / ITSM usage:
        ``pcm.session_maker`` logs in to ITSM (headed login flow with password/OTP
        through ``runtime``) and writes storage state to
        ``pcm.get_itsm_session_file_path(runtime)``. Up to 5 worker threads launch
        headed Chromium with that storage state, search each CR on ITSM, read the
        work-detail table and download plans via ``pcm.install_plan_downloader``,
        ``pcm.backout_plan_downloader`` and ``pcm.test_plan_downloader`` wrapped in
        ``pcm.call_with_modal_ack`` (ITSM modal acknowledgement / locking token).
        ``pcm.session_breaker`` logs out and deletes the session file once all
        worker futures succeed.

    File writes:
        Attachment files are saved under each CR's region folder
        ``PLAN_FILES_DOWNLOAD_FOLDER/<date>/<region>/<CR>_<circle>/{Install,Backout,Test}
        Plans/``. Selected region root folders are pre-created. ``run_task`` writes
        no zip or workbook; ``download_name`` is the primary region's directory
        path and the Download endpoint builds a consolidated zip on demand.

    Runtime status values:
        Sets ``runtime["status"]`` to ``"Running"`` only (plus ``download_ready``
        False at start). ``views.start_task``'s ``_runner`` sets final
        ``runtime["status"]`` to ``result["status"]`` (``"Completed"``) for dict
        returns, ``"Completed"`` with ``download_ready=False`` for the non-dict
        ``JsonResponse`` early return, and ``"Failed"`` if an exception escapes.

    Args:
        request: Django request (accepted for runner signature; unused here).
        task: Task dict with ``name`` (passed to login helpers as well).
        runtime: Mutable per-run runtime dictionary.
        GLOBAL_LOGS: Log list appended/extended (new list when falsy).
        timestamp_fn: Optional timestamp callable (defaults to ``_timestamp``).
        selected_date: Night date string parseable by ``dateutil.parser.parse``.
        user_email: User email used for ITSM login/credential lookup.
        user_name: Unused (accepted for runner signature compatibility).
        regions: Selected region names/keys (when None, per-CR regions still drive
            download subfolders and no region filter is applied).

    Returns:
        dict: ``{"status": "Completed", "message": f"{task['name']} completed
            successfully.", "download_ready": True, "download_name": str(primary
            region plan folder), "counts": {}}`` on normal completion (even when
            zero CRs matched or no attachments existed).

        ``django.http.JsonResponse``: HTTP 400 ``{"ok": False, "message": "No CR
            found for the selected date."}`` when no master CRs exist for the
            execution date.

    Raises:
        ValueError: If ``selected_date`` cannot be parsed by ``dateutil``.
        TypeError: If ``selected_date`` is None/invalid type, or from the
            two-argument ``logs.append`` in ``page_tasks`` on a batch-level error.
        Exception: Database errors and worker/login exceptions are appended (with
            traceback) to ``GLOBAL_LOGS`` and re-raised (bare ``raise``).
    """
    global glogs
    global queue_

    queue_ = Queue()
    glogs = Queue()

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
            # Fallback clears all SelectedDateTable rows, not only this execution date.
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
        cr_wise_status_df = cr_wise_status_df.loc[
            cr_wise_status_df["Install_Test_Plan_Downloads"].astype(str).str.lower().str.strip() != 'success'
        ]


        planning_status_norm = _norm_series(selected_data_df["Planning Status"])

        selected_data_df = selected_data_df.loc[
            planning_status_norm.eq("planned")
        ]

        to_be_filter_crs = list(cr_wise_status_df["cr_no"].astype(str).str.strip().unique())
        selected_data_df = selected_data_df.loc[
            selected_data_df["CR No"].astype(str).str.strip().isin(to_be_filter_crs)
        ]

        # Only the selected regions participate; a CR is downloaded only under
        # the region folder that it belongs to.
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
        unique_crs = list(
            planning_sheet_df["CR No"].astype(str).str.strip().unique()
        )

        cr_to_circle_dict = dict(
            zip(
                planning_sheet_df["CR No"].astype(str).str.strip(),
                planning_sheet_df["Circle"].astype(str).str.strip(),
            )
        )

        cr_to_region_dict = dict(
            zip(
                planning_sheet_df["CR No"].astype(str).str.strip(),
                planning_sheet_df["Region"].astype(str).str.strip(),
            )
        )

        # Create every selected region folder up front.
        for region_key in selected_region_keys:
            region_folder = str(
                format_env_path(
                    "PLAN_FILES_DOWNLOAD_FOLDER",
                    task_date_label(3, date_),
                    region_key,
                )
            )
            os.makedirs(region_folder, exist_ok=True)

        GLOBAL_LOGS = plan_files_downloader(
            unique_crs,
            cr_to_circle_dict,
            cr_to_region_dict,
            GLOBAL_LOGS,
            user_email,
            runtime,
            task,
            timestamp_fn,
            date_,
        )
    
    except Exception as e:
        GLOBAL_LOGS.append(
            f"{traceback.format_exc()}\n{e.__class__.__name__}\n{e}"
        )
        raise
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
            # The Download endpoint builds the consolidated zip from the
            # per-region folders; point the private fallback at the primary
            # region folder.
            "download_name": str(
                format_env_path(
                    "PLAN_FILES_DOWNLOAD_FOLDER",
                    task_date_label(3, date_),
                    region_name,
                )
            ),
            "counts": {},
        }
