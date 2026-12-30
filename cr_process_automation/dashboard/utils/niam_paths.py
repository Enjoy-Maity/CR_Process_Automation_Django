"""
Region-scoped filesystem locations for the two NIAM workbooks.

The RITM template and result workbooks follow the same hierarchy as the other
task artefacts::

    settings.HOST_DOWNLOAD_FOLDER/{night}/{NIAM_Excel_files}/{Region-name}/

The night date is the date shown in the UI (``%d_%b_%Y``).  Credentials and
browser session files stay per user/run; only the workbooks are region-based.

Imported by ``dashboard.views``, ``dashboard.utils.region_paths`` (task 9
path resolution) and the NIAM task modules
(``dashboard.task_modules.niam_ticket_generation.tasks`` and
``niam_ticket_generation_tasks``). Paths are only built here, never created.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional

from django.conf import settings

from .region_paths import DEFAULT_REGION, safe_region, task_date_label


NIAM_TASK_FOLDER = "NIAM_Excel_files"


def niam_date_folder(date_: datetime) -> str:
    """Return the night folder label ``%d_%b_%Y`` used by both NIAM workbooks.

    Delegates to ``task_date_label(9, date_)`` (e.g. ``30_Dec_2026``); month
    abbreviations follow the process locale like other ``strftime`` labels.
    """
    return task_date_label(9, date_)


def niam_region_root(date_: datetime, region: Optional[str] = None) -> Path:
    """Return the root folder for one night's NIAM workbooks in one region.

    Resolves to ``<HOST_DOWNLOAD_FOLDER>/<dd_Mon_yyyy>/NIAM_Excel_files/<safe_region>``.
    A falsy or ``None`` *region* falls back to ``DEFAULT_REGION`` (``"all"``).

    Args:
        date_: Night date used for the folder label.
        region: Optional region name or key.

    Returns:
        Full directory ``Path`` (not created on disk).
    """
    return (
        Path(settings.HOST_DOWNLOAD_FOLDER)
        / niam_date_folder(date_)
        / NIAM_TASK_FOLDER
        / safe_region(region or DEFAULT_REGION)
    )


def niam_template_path_for(
    date_: datetime,
    region: Optional[str] = None,
) -> Path:
    """Return the RITM Input (template) workbook path for a night and region.

    File name is ``RITM Input_PS_Core_<date_folder>.xlsx`` inside
    :func:`niam_region_root`.

    Args:
        date_: Night date.
        region: Optional region name/key (defaults to ``"all"``).

    Returns:
        Full workbook ``Path`` (not created on disk).
    """
    return (
        niam_region_root(date_, region)
        / f"RITM Input_PS_Core_{niam_date_folder(date_)}.xlsx"
    )


def niam_output_path_for(
    date_: datetime,
    region: Optional[str] = None,
) -> Path:
    """Return the RITM Output (result) workbook path for a night and region.

    File name is ``RITM Output_PS_Core_<date_folder>.xlsx`` inside
    :func:`niam_region_root`.

    Args:
        date_: Night date.
        region: Optional region name/key (defaults to ``"all"``).

    Returns:
        Full workbook ``Path`` (not created on disk).
    """
    return (
        niam_region_root(date_, region)
        / f"RITM Output_PS_Core_{niam_date_folder(date_)}.xlsx"
    )
