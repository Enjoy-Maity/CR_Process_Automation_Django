"""Shared helpers for the Night-SPOC dashboard features."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from django.utils import timezone

DATE_FORMAT = "%Y-%m-%d"


def default_execution_date() -> date:
    """The execution date for the current night: T+1 (tomorrow)."""
    return timezone.localdate() + timedelta(days=1)


def resolve_execution_date(raw) -> tuple[date | None, str]:
    """Parse ``?date=YYYY-MM-DD``, defaulting to T+1.

    Returns:
        (date, error): ``date`` is None and ``error`` is a user-facing message
        when the value is invalid.
    """
    if not raw:
        return default_execution_date(), ""
    try:
        return datetime.strptime(str(raw).strip(), DATE_FORMAT).date(), ""
    except ValueError:
        return None, "Invalid date format. Use YYYY-MM-DD."
