"""Shared empty-cell highlighting for planning-sheet style workbooks.

The Final Email Package and the CR History download use the same two column
lists, so a blank / whitespace / NA cell is flagged identically in both.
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
    """Blank, whitespace-only, NaN/NaT, or NA/N/A."""
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return not text or text.casefold() in _EMPTY_MARKERS


def highlight_empty_cells(worksheet, column_names, red_columns) -> None:
    """Red-fill empty cells in *red_columns* (matched by sheet column name)."""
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
