"""Shared empty-cell highlighting for planning-sheet style workbooks.

The Final Email Package and the CR History download use the same two column
lists, so a blank / whitespace / NA cell is flagged identically in both.

Imported by ``dashboard.Region_CRs.views`` (CR History download) and
``dashboard.task_modules.final_email_package.tasks`` (Final Email Package).
"""

from __future__ import annotations

import pandas as pd
from openpyxl.styles import Font, PatternFill

# Columns whose blank / whitespace / NA cells are flagged red.
RED_WHEN_EMPTY_COLUMNS = [
    "S.No.",
    "MS/Project",
    "Execution Date",
    "Maintainence Window",
    "CR No",
    "Priority",
    "Risk",
    "Region",
    "Circle",
    "Node Details",
    "Node Count",
    "Activity Description",
    "BPMS CR (Yes/No)",
    "Planning Status",
    "Activity Executor",
    "Auditor Name",
    "Technical Validator",
    "Service Affecting",
    "Impact",
    "Test Cases",
    "KPI SPOC (Night)",
    "KPI SPOC (Morning)",
    "Inter-Domain Activity",
    "Inter-Domain KPI Required",
    "Activity Type",
    "Vendor",
    "Protocol",
    "Execution Type",
    "Team",
    "Scheduled Start Date+",
    "Scheduled End Date+",
]

# Columns that are never coloured, even when empty.
NO_EMPTY_RULE_COLUMNS = [
    "Activity Status",
    "Reason For Rollback/Cancel",
    "KPI Name",
    "Inter-Domain Measuring KPIs",
    "CLI Availability",
    "NIAM Ticket Required (Yes/No)",
    "NIAM Node Type",
    "Additional Info",
]

_EMPTY_MARKERS = {"na", "n/a"}
_EMPTY_FILL = PatternFill("solid", fgColor="FF0000")
_EMPTY_FONT = Font(bold=True, color="000000")


def is_empty_value(value) -> bool:
    """Return True for blank, whitespace-only, NaN/NaT/NA, or ``"NA"``/``"N/A"``.

    ``"na"`` and ``"n/a"`` are matched case-insensitively after stripping.
    Numeric zero (``0``, ``0.0``) and boolean ``False`` are not considered
    empty. Array-like values that make ``pd.isna`` non-scalar are handled via
    string conversion rather than raising.

    Args:
        value: Cell value (or DataFrame cell value) to inspect.

    Returns:
        True if the value should be flagged as empty.
    """
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except (TypeError, ValueError):
        # Array-like values make "if pd.isna(...)" raise ValueError; use text below.
        pass
    text = str(value).strip()
    return not text or text.casefold() in _EMPTY_MARKERS


def highlight_empty_cells(worksheet, column_names, red_columns) -> None:
    """Red-fill empty cells in *red_columns* (matched by sheet column name).

    Treats row 1 as the header row and inspects rows ``2..worksheet.max_row``.
    ``column_names`` maps worksheet columns positionally (1-based in the order
    given), and only columns whose name is in *red_columns* are checked. Empty
    cells get a solid ``FF0000`` fill and bold black font, replacing any
    previous fill/font on those cells; non-empty cells are left untouched.

    Callers pass ``RED_WHEN_EMPTY_COLUMNS`` (or their own list) as
    *red_columns*; ``NO_EMPTY_RULE_COLUMNS`` lists columns that must stay
    uncoloured and are therefore excluded by callers.

    Args:
        worksheet: ``openpyxl`` worksheet modified in place.
        column_names: Sequence of column header names aligned with columns
            1..N of the worksheet.
        red_columns: Iterable of column names eligible for red highlighting.

    Returns:
        None.
    """
    red = set(red_columns)
    names = list(column_names)
    for row_index in range(2, worksheet.max_row + 1):
        for column_index, name in enumerate(names, start=1):
            if name not in red:
                continue
            cell = worksheet.cell(row=row_index, column=column_index)
            if is_empty_value(cell.value):
                cell.fill = _EMPTY_FILL
                cell.font = _EMPTY_FONT
