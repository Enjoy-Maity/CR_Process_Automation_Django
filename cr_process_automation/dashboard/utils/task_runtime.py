"""
Per-user, per-task execution contexts.

Historically the dashboard kept ONE global runtime dict per task id
(``TASK_RUNTIME``) plus module-level globals inside each task module. That made
two users running the same task clobber each other. This module gives every
(user, task) pair its own isolated runtime context with its own log buffer and
its own OTP/password events, and can load a *fresh* copy of a task module so the
module-level globals inside it are private to a single run.

Nothing here touches the database; callers decide what to persist.

Thread-safety contract: ``_RuntimeRegistry`` guards every access to its
``_contexts`` mapping with a ``threading.RLock``, and ``begin_if_idle`` makes
the check-and-create step atomic. Context dictionaries returned by the
registry are *live shared objects* (not copies): worker threads and request
handlers read/write their keys directly without holding the registry lock,
while password/OTP handshakes synchronise through each context's own
``threading.Event`` objects. Use ``run_key`` to reject stale auth posts.

Imported by ``dashboard.views``, ``dashboard.middleware``, ``dashboard.apps``
(startup reconciliation and cleanup) and ``dashboard.utils.device_sessions``,
and tested in ``Tests.dashboard.test_dashboard``.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import threading
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from dateutil import parser as date_parser
from django.conf import settings

from .region_paths import format_env_path, primary_region, task_date_label

# Tasks that authenticate against ITSM (password + OTP iframes).
TASK_REQUIRES_AUTH = {1, 2, 3, 4, 5}


def requires_auth(task_id: int) -> bool:
    """Return True when *task_id* prompts for ITSM password and/or OTP."""
    return task_id in TASK_REQUIRES_AUTH


def _empty_counts() -> Dict[str, int]:
    """Return a fresh dict of zeroed CR counters for a runtime context."""
    return {
        "total_crs": 0,
        "north_crs": 0,
        "west_crs": 0,
        "east_crs": 0,
        "south_crs": 0,
    }


def make_runtime(task_id: int) -> Dict[str, Any]:
    """Build a brand-new runtime context (fresh events, fresh log buffer).

    Every call creates new ``pwd_event`` and ``otp_event`` ``threading.Event``
    instances, an empty ``logs`` list, a random hex ``run_key``, and initial
    status ``"Pending"`` with ``started_at=None`` and ``download_ready=False``.
    Nothing is registered in ``RUN_REGISTRY`` here.

    Args:
        task_id: Task identifier; also determines ``requires_auth``.

    Returns:
        New mutable context dictionary.
    """
    return {
        "task_id": task_id,
        "run_key": uuid.uuid4().hex,
        "status": "Pending",
        "started_at": None,
        "download_ready": False,
        "download_name": "",
        "download_url": "",
        "logs": [],
        "run_dir": "",
        "requires_auth": requires_auth(task_id),
        # Password fields
        "password_required": False,
        "password": None,
        "pwd_event": threading.Event(),
        # OTP fields
        "otp_required": False,
        "otp": None,
        "otp_event": threading.Event(),
        # Read-only notice fields (e.g. Microsoft Authenticator sign-in code)
        "notice_required": False,
        "notice_text": "",
        # Blocking dialog fields (e.g. missing/wrong NIAM credentials)
        "alert_required": False,
        "alert_title": "",
        "alert_text": "",
        "alert_seq": 0,
        **_empty_counts(),
    }


class _RuntimeRegistry:
    """Thread-safe map of ``(user_id, task_id)`` -> runtime context.

    All mapping lookups and mutations acquire ``self._lock`` (a reentrant
    ``threading.RLock``), so mapping structure is never corrupted by concurrent
    callers. Values stored in the map are returned by reference: field-level
    mutations on a context dict are not serialised by the registry lock.
    Prefer ``begin_if_idle`` over ``peek`` + ``begin`` when starting runs.
    """

    def __init__(self) -> None:
        """Create an empty registry protected by a reentrant lock."""
        self._lock = threading.RLock()
        self._contexts: Dict[Any, Dict[str, Any]] = {}

    def begin(self, user_id: Any, task_id: int) -> Dict[str, Any]:
        """Create a new context and unconditionally store it for ``(user_id, task_id)``.

        Overwrites any previous context for that key (even an active one), sets
        ``started_at = time.time()`` and leaves ``status == "Pending"`` (caller
        updates status when the worker starts). Prefer ``begin_if_idle`` when
        concurrent start requests are possible.

        Args:
            user_id: Owning user primary key.
            task_id: Task identifier.

        Returns:
            The newly stored (live) context dictionary.
        """
        ctx = make_runtime(task_id)
        ctx["started_at"] = time.time()
        with self._lock:
            self._contexts[(user_id, task_id)] = ctx
        return ctx

    def begin_if_idle(
        self, user_id: Any, task_id: int, active_statuses
    ) -> Optional[Dict[str, Any]]:
        """Start a run only when this (user, task) has no active context.

        ``peek`` followed by ``begin`` is racy: two simultaneous start requests
        can both pass the check, and the second context then replaces the first
        while its thread is still running. Check, mark Running, and insert under
        one lock so a second request cannot slip in while the first is Pending.

        A brand-new context is created and inserted with ``status="Running"``
        and ``started_at=time.time()`` atomically before this method returns.

        Args:
            user_id: Owning user primary key.
            task_id: Task identifier.
            active_statuses: Collection of status strings considered active.

        Returns:
            The new context dict, or ``None`` if an existing context's status
            is in ``active_statuses``.
        """
        with self._lock:
            existing = self._contexts.get((user_id, task_id))
            if existing and existing.get("status") in active_statuses:
                return None
            ctx = make_runtime(task_id)
            ctx["status"] = "Running"
            ctx["started_at"] = time.time()
            self._contexts[(user_id, task_id)] = ctx
            return ctx

    def peek(self, user_id: Any, task_id: int) -> Optional[Dict[str, Any]]:
        """Return the current context for ``(user_id, task_id)`` or ``None``.

        Lookup itself is lock-protected; the returned dict (when present) is
        the live shared object.
        """
        with self._lock:
            return self._contexts.get((user_id, task_id))

    def get(
        self, user_id: Any, task_id: int, run_key: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Return the current context, optionally requiring an exact run key.

        Auth submissions must use ``run_key`` so a stale iframe/form cannot set
        the event of a newer run for the same (user, task). Both sides of the
        comparison are stringified, so a non-string stored ``run_key`` still
        compares consistently.

        Args:
            user_id: Owning user primary key.
            task_id: Task identifier.
            run_key: Optional run key that must match ``ctx["run_key"]``; when
                ``None`` no run-key check is performed.

        Returns:
            The live context dict, or ``None`` if absent or ``run_key``
            differs from the stored run key.
        """
        ctx = self.peek(user_id, task_id)
        if ctx is None:
            return None
        if run_key is None:
            return ctx
        return ctx if str(ctx.get("run_key", "")) == str(run_key) else None

    def all_for_user(self, user_id: Any) -> Dict[int, Dict[str, Any]]:
        """Return ``{task_id: context}`` for all live runs of *user_id*.

        Builds a new mapping under the lock; the context values inside it are
        still the live shared dictionaries.

        Args:
            user_id: Owning user primary key.

        Returns:
            Dict mapping each ``task_id`` to its live context dict.
        """
        with self._lock:
            return {
                task_id: ctx
                for (uid, task_id), ctx in self._contexts.items()
                if uid == user_id
            }

    def all_contexts(self) -> List[Dict[str, Any]]:
        """Snapshot every live run context, for startup reconciliation.

        Returns a shallow list copy taken under the lock; context dicts remain
        shared and mutable.
        """
        with self._lock:
            return list(self._contexts.values())

    def set(self, user_id: Any, task_id: int, ctx: Dict[str, Any]) -> None:
        """Store caller-supplied context *ctx* for ``(user_id, task_id)``.

        Stores the exact dict reference (no copying or ``run_key`` generation)
        under the lock, replacing any previous entry.
        """
        with self._lock:
            self._contexts[(user_id, task_id)] = ctx

    def clear(self, user_id: Any, task_id: int) -> None:
        """Remove the context for ``(user_id, task_id)`` if present (no-op if absent)."""
        with self._lock:
            self._contexts.pop((user_id, task_id), None)

    def clear_all_for_user(self, user_id: Any) -> None:
        """Drop every live run context owned by a user (logout / idle expiry).

        Removes entries from the registry map only; worker threads holding
        references to those dicts are not stopped by this method.
        """
        with self._lock:
            for key in [k for k in self._contexts if k[0] == user_id]:
                self._contexts.pop(key, None)


def load_fresh_module(module_path: str):
    """Import *module_path* into a fresh module instance private to this run.

    Import *module_path* and return a fresh module object whose globals are
    private to this run. The module body is re-executed onto a new module
    instance under a unique ``_cr_run_<hex>`` name in ``sys.modules``, so
    module-level state (``glogs`` etc.) used by the automation code is no
    longer shared between concurrent runs of the same task. The canonical
    ``sys.modules[module_path]`` entry is never overwritten; the uniquely
    named entry is intentionally kept in ``sys.modules`` so runtime imports
    referencing it keep resolving.

    Falls back to the shared cached module if a file path cannot be resolved
    (missing ``__file__`` or ``spec_from_file_location`` returns no loader).
    If module execution raises, the temporary ``sys.modules`` entry is removed
    before re-raising.

    Args:
        module_path: Dotted import path of the task module.

    Returns:
        Fresh module object (or the shared module on fallback).

    Raises:
        ImportError: If ``module_path`` cannot be imported initially.
        BaseException: Any exception raised while executing the fresh module
            body propagates after cleanup.
    """
    base = importlib.import_module(module_path)
    module_file = getattr(base, "__file__", None)
    if not module_file:
        return base

    unique_name = f"_cr_run_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(unique_name, module_file)
    if spec is None or spec.loader is None:
        return base

    module = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(unique_name, None)
        raise
    return module


# Shared, process-wide registry instance.
RUN_REGISTRY = _RuntimeRegistry()


def run_output_dir(run_key: str) -> Path:
    """Return (creating it if needed) the private output dir for a run.

    Located at ``Path(settings.MEDIA_ROOT) / "task_runs" / run_key``; created
    with ``mkdir(parents=True, exist_ok=True)`` before returning.

    Args:
        run_key: Unique run identifier from the runtime context.

    Returns:
        Directory ``Path`` that exists on disk.
    """
    root = Path(settings.MEDIA_ROOT) / "task_runs" / run_key
    root.mkdir(parents=True, exist_ok=True)
    return root


def _as_datetime(selected_date: Any) -> datetime:
    """Parse *selected_date* into a date/datetime for path formatting.

    ``None`` or ``""`` use ``datetime.now()``; values exposing ``strftime``
    (``date`` or ``datetime``) are returned unchanged; other values (strings)
    are parsed by ``dateutil.parser.parse``.
    """
    if selected_date is None or selected_date == "":
        return datetime.now()
    if hasattr(selected_date, "strftime"):
        return selected_date
    return date_parser.parse(str(selected_date))


def shared_input_paths(selected_date: Any = None, regions=None) -> Dict[str, str]:
    """Return canonical paths of the two shared input files for a night/region.

    The files are shared between users (protected by the task-module file
    locks); the region folder is the isolation boundary.  When several regions
    are selected, the primary (first) region is the one recorded here and the
    finished artefact is copied to every selected region by the caller.

    The folder label uses ``task_date_label(1, parsed)`` (``%d-%b-%y``) and the
    primary region from ``primary_region(regions)`` (``"all"`` when omitted).
    The raw report filename uses ``%Y-%m-%d`` of *parsed*; the planning sheet
    filename is ``os.getenv("PLANNING_SHEET_WORKBOOK_NAME",
    "Standard_Planning_Sheet.xlsx")``. A key is ``""`` when its corresponding
    env var (``RAW_REPORT_DOWNLOAD_FOLDER`` or
    ``PLANNING_SHEET_DOWNLOAD_FOLDER``) is unset/empty.

    Args:
        selected_date: Night date (``None``/``""`` -> today via ``datetime.now()``).
        regions: Selected regions (primary/first region folder is used).

    Returns:
        Dict with keys ``"raw_report_file"`` and ``"planning_sheet"`` mapping
        to path strings (or ``""`` when unconfigured).

    Raises:
        ValueError: If *selected_date* is a string ``dateutil`` cannot parse.
    """
    parsed = _as_datetime(selected_date)
    folder_date = task_date_label(1, parsed)
    region = primary_region(regions)

    raw_report_file = ""
    if os.getenv("RAW_REPORT_DOWNLOAD_FOLDER", ""):
        raw_report_file = str(
            format_env_path("RAW_REPORT_DOWNLOAD_FOLDER", folder_date, region)
            / f"PS_Core_Raw_Report_{parsed.strftime('%Y-%m-%d')}.csv"
        )

    planning_sheet = ""
    if os.getenv("PLANNING_SHEET_DOWNLOAD_FOLDER", ""):
        planning_sheet = str(
            format_env_path("PLANNING_SHEET_DOWNLOAD_FOLDER", folder_date, region)
            / os.getenv("PLANNING_SHEET_WORKBOOK_NAME", "Standard_Planning_Sheet.xlsx")
        )

    return {
        "raw_report_file": raw_report_file,
        "planning_sheet": planning_sheet,
    }


def isolate_output(runtime: Dict[str, Any], source) -> Optional[str]:
    """Copy a completed run's output file into its private run directory.

    Copies *source* with ``shutil.copy2`` (preserving metadata and basename)
    into ``runtime["run_dir"]`` (or ``run_output_dir(runtime["run_key"])`` when
    ``run_dir`` is falsy), creating the directory if needed, so users
    downloading the same task never overwrite each other. Does not mutate
    *runtime* itself; the caller stores the returned path. Returns the new path
    (or ``None`` when there is nothing to copy).

    Args:
        runtime: Run context dict providing ``run_dir`` or ``run_key``.
        source: Path to the completed output artefact.

    Returns:
        Destination file path string, or ``None`` if *source* is falsy or not
        an existing file.

    Raises:
        KeyError: If ``runtime`` has neither a non-empty ``run_dir`` nor ``run_key``.
    """
    if not source:
        return None
    src = Path(str(source))
    if not src.is_file():
        return None

    run_dir = Path(runtime.get("run_dir") or run_output_dir(runtime["run_key"]))
    run_dir.mkdir(parents=True, exist_ok=True)
    dest = run_dir / src.name
    try:
        # Avoid shutil.SameFileError when output was already written to run_dir.
        if src.resolve() == dest.resolve():
            return str(dest)
    except OSError:
        pass

    import shutil

    shutil.copy2(src, dest)
    return str(dest)
