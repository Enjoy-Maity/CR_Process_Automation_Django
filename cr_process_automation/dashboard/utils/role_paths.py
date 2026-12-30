"""Role- and user-based output folders for server-side artefacts.

New features write under::

    /Automation/PS_Core_Automation/<Role folder>/<dd-b-yyyy>/<User name>/<Feature>/

``Task_Wise_Automation`` is the existing planner tree for Validator-level
downloads; the Manager/Night_SPOC/Executor folders sit next to it. Only NEW
features use this hierarchy - the planner task paths (``region_paths`` and the
env vars in ``dashboard.__init__``) are untouched. The root is computed as
``Path(settings.HOST_DOWNLOAD_FOLDER).parent`` (the ``PS_Core_Automation``
folder in the standard deployment layout).

Imported by ``dashboard.features.validator.team_availability_exports`` (and
new role-scoped export features) and tested in ``Tests.dashboard.test_log_format``.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from dashboard import access
from dashboard.utils.region_paths import safe_user_name

ROLE_OUTPUT_FOLDERS = {
    access.ROLE_ADMIN: "Manager",
    access.ROLE_VALIDATOR: "Task_Wise_Automation",
    access.ROLE_NIGHT_SPOC: "Night_SPOC",
    access.ROLE_EXECUTOR: "Executor",
}

DATE_LABEL_FORMAT = "%d-%b-%Y"  # 30-Dec-2026
_INVALID_FOLDER_CHARS = '\\/:*?"<>|'


def safe_folder_name(value, fallback: str = "General") -> str:
    """Return a Windows-safe single folder name for *value*.

    Collapses runs of whitespace to single spaces, replaces ``\\/:*?"<>|`` with
    ``_``, strips leading/trailing spaces and dots (which Windows rejects in
    directory names), and truncates to 120 characters.

    Args:
        value: Candidate folder label (e.g. a feature title).
        fallback: Returned when the cleaned label is empty.

    Returns:
        Sanitised, non-empty folder name string.
    """
    text = " ".join(str(value or "").split())
    for char in _INVALID_FOLDER_CHARS:
        text = text.replace(char, "_")
    return text.strip(" .")[:120] or fallback


def automation_root() -> Path:
    """Return ``Path(settings.HOST_DOWNLOAD_FOLDER).parent`` (not created here)."""
    return Path(settings.HOST_DOWNLOAD_FOLDER).parent


def role_folder(user_or_role) -> str:
    """Map a role string or user object to its top-level output folder name.

    Strings are treated directly as role keys; any other object is resolved via
    ``access.user_role``. Unknown or missing roles fall back to the Executor
    folder (``"Executor"``).

    Args:
        user_or_role: Role string from ``dashboard.access`` or a Django user.

    Returns:
        One of ``"Manager"``, ``"Task_Wise_Automation"``, ``"Night_SPOC"`` or
        ``"Executor"``.
    """
    role = (
        user_or_role
        if isinstance(user_or_role, str)
        else access.user_role(user_or_role)
    )
    return ROLE_OUTPUT_FOLDERS.get(role, ROLE_OUTPUT_FOLDERS[access.ROLE_EXECUTOR])


def role_output_dir(user, feature: str, day: date | None = None) -> Path:
    """Return the per-role/per-user folder for one feature (not created here).

    Layout::

        <parent of HOST_DOWNLOAD_FOLDER>/<role folder>/<dd-b-yyyy>/<safe username>/<safe feature>

    ``day`` defaults to ``timezone.localdate()`` and ``user.username`` defaults
    to ``"anonymous"`` when absent or blank. The directory is only computed,
    never created on disk.

    Args:
        user: User object whose role and username scope the path.
        feature: Feature label (sanitised with :func:`safe_folder_name`).
        day: Optional ``date`` override for the date segment.

    Returns:
        Full ``Path`` for the feature's output artefacts.
    """
    day = day or timezone.localdate()
    username = getattr(user, "username", "") or "anonymous"
    return (
        automation_root()
        / role_folder(user)
        / day.strftime(DATE_LABEL_FORMAT)
        / safe_user_name(username)
        / safe_folder_name(feature)
    )
