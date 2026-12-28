"""Import the Ericsson holiday calendar (Excel/CSV/PDF) into ``HolidayCalendar``.

Two layouts are supported:
- Ericsson office-matrix sheets (``Occasion | Date | Day | <office> | ...``):
  every office column marked on a row observes that holiday, and each marked
  ``(date, office)`` pair is stored under its canonical office label.
- Flat date + name exports (fallback when no matrix header is found): for every
  row the parser looks for the first cell that parses as a date and the first
  remaining text cell that looks like a holiday name (header rows are skipped).

PDF calendars are read through ``pdfplumber`` table extraction and then parsed
with the same matrix/flat logic as spreadsheets.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import urllib.error
import urllib.request
from datetime import date, datetime

logger = logging.getLogger(__name__)

XLSX_SUFFIXES = (".xlsx", ".xlsm", ".xltx")
LEGACY_XLS_SUFFIXES = (".xls",)
PDF_SUFFIXES = (".pdf",)
DATE_FORMATS = (
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d %b %Y",
    "%d %B %Y",
)
YEARLESS_FORMATS = ("%d-%b", "%d/%m", "%d %b", "%d %B", "%b %d", "%B %d")
HEADER_WORDS = ("holiday", "date", "name", "occasion", "occassion", "location", "office")
NOTE_MARKERS = ("please note", "highlighted in orange")
WEEKDAY_NAMES = {
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun",
}

# Editable mapping of Ericsson sheet column labels to canonical Team Availability
# office_location values (see dashboard.Team.views.OFFICE_LOCATIONS). Column labels
# not listed here are stored verbatim (with normalised whitespace).
OFFICE_ALIASES = {
    "UP /Noida/ Uttrakhand": "India - Noida",
    "DEL/HR": "India - Gurugram",
    "TN": "India - Chennai",
    "West Bengal": "India - Kolkata",
    "AP / Tel": "India - Hyderabad",
    "MH /Pune/Goa/Guj / MP/ CG": "India - Pune",
}


def _to_date(value, default_year: int | None = None):
    """Best-effort conversion of a spreadsheet cell to a ``date``."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    if default_year:
        for fmt in YEARLESS_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
            except ValueError:
                continue
            return parsed.replace(year=default_year).date()
    return None


def _looks_like_header(text: str) -> bool:
    lowered = text.strip().lower()
    return not lowered or any(word in lowered for word in HEADER_WORDS)


def parse_rows(rows, default_year: int | None = None) -> list:
    """Return deduplicated ``(date, name)`` pairs from raw spreadsheet rows."""
    parsed = {}
    for row in rows:
        cells = [cell for cell in row if cell not in (None, "")]
        if len(cells) < 2:
            continue
        day = None
        name = None
        for cell in cells:
            if day is None:
                candidate = _to_date(cell, default_year)
                if candidate is not None:
                    day = candidate
                    continue
            if name is None and isinstance(cell, str) and not _to_date(cell, default_year):
                if not _looks_like_header(cell):
                    name = cell.strip()
        if day is not None and name:
            parsed[day] = name
    return sorted(parsed.items())


def _clean_label(value) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _canonical_office(label: str) -> str:
    cleaned = _clean_label(label)
    if cleaned in OFFICE_ALIASES:
        return OFFICE_ALIASES[cleaned]
    lowered = cleaned.lower()
    for alias, target in OFFICE_ALIASES.items():
        if alias.lower() == lowered:
            return target
    return cleaned


def _is_day_header(text: str) -> bool:
    return _clean_label(text).lower() in ("day", "days", "weekday", "day of week")


def _is_date_header(text: str) -> bool:
    return "date" in _clean_label(text).lower()


def _is_note_cell(text) -> bool:
    """True for footnote cells such as 'Please note- ... highlighted in orange'."""
    lowered = _clean_label(text).lower()
    return any(marker in lowered for marker in NOTE_MARKERS)


def _is_occasion_header(text: str) -> bool:
    lowered = _clean_label(text).lower()
    if _is_note_cell(lowered):
        return False
    return lowered in ("name", "occassion", "occasions") or any(
        word in lowered for word in ("occasion", "holiday", "festival")
    )


def _matrix_header(row):
    """Return ``(date_idx, occasion_idx, office_cols)`` if *row* is a matrix header."""
    date_idx = None
    occasion_idx = None
    office_cols = {}
    for idx, cell in enumerate(row):
        if not isinstance(cell, str) or not cell.strip():
            continue
        if _is_note_cell(cell):
            continue
        if _is_day_header(cell):
            continue
        if _is_date_header(cell):
            if date_idx is None:
                date_idx = idx
            continue
        if _is_occasion_header(cell):
            if occasion_idx is None:
                occasion_idx = idx
            continue
        office_cols[idx] = _clean_label(cell)
    if (date_idx is not None or occasion_idx is not None) and len(office_cols) >= 2:
        return date_idx, occasion_idx, office_cols
    return None


def _has_mark(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _matrix_occasion(row, date_idx, occasion_idx, office_cols, default_year):
    if occasion_idx is not None and occasion_idx < len(row):
        value = row[occasion_idx]
        if (
            isinstance(value, str)
            and value.strip()
            and _to_date(value, default_year) is None
        ):
            return _clean_label(value)
    excluded = set(office_cols) | {date_idx, occasion_idx}
    for idx, cell in enumerate(row):
        if idx in excluded or not isinstance(cell, str) or not cell.strip():
            continue
        cleaned = _clean_label(cell)
        if _to_date(cleaned, default_year) is not None:
            continue
        if cleaned.lower() in WEEKDAY_NAMES or _looks_like_header(cleaned):
            continue
        return cleaned
    return ""


def parse_matrix_rows(rows, default_year: int | None = None):
    """Parse an office-matrix sheet into sorted ``(date, office, name)`` triples.

    Returns ``None`` when no matrix header row is found (so callers can fall back
    to :func:`parse_rows`). Multiple occasions on the same date for the same
    canonical office are merged into one name separated by ``"; "``.
    """
    iterator = iter(rows)
    header = None
    for row in iterator:
        header = _matrix_header(row)
        if header is not None:
            break
    if header is None:
        return None

    date_idx, occasion_idx, office_cols = header
    merged = {}
    for row in iterator:
        if date_idx is not None:
            raw_day = row[date_idx] if date_idx < len(row) else None
            day = _to_date(raw_day, default_year)
        else:
            day = None
            excluded = set(office_cols) | {occasion_idx}
            for idx, cell in enumerate(row):
                if idx in excluded:
                    continue
                day = _to_date(cell, default_year)
                if day is not None:
                    break
        if day is None:
            continue
        name = _matrix_occasion(row, date_idx, occasion_idx, office_cols, default_year)
        if not name:
            continue
        for idx, label in office_cols.items():
            mark = row[idx] if idx < len(row) else None
            if not _has_mark(mark):
                continue
            office = _canonical_office(label)
            if not office:
                continue
            key = (day, office)
            if key in merged:
                parts = merged[key].split("; ")
                if name not in parts:
                    merged[key] = f"{merged[key]}; {name}"
            else:
                merged[key] = name
    return sorted((day, office, name) for (day, office), name in merged.items())


def rows_from_pdf(data: bytes):
    """Yield normalised table rows from an uploaded/exported PDF calendar."""
    import pdfplumber

    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as exc:
        raise ValueError(f"Not a valid PDF file: {exc}") from exc
    try:
        for page in pdf.pages:
            for table in page.extract_tables():
                for row in table:
                    yield [
                        " ".join(cell.split()) if isinstance(cell, str) else cell
                        for cell in row
                    ]
    finally:
        pdf.close()


def rows_from_bytes(data: bytes, filename: str = ""):
    """Yield rows from an uploaded/exported Excel, CSV or PDF file."""
    suffix = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if suffix in PDF_SUFFIXES:
        yield from rows_from_pdf(data)
        return
    if suffix in LEGACY_XLS_SUFFIXES:
        raise ValueError("Legacy .xls files are not supported - save as .xlsx or CSV.")
    if suffix in XLSX_SUFFIXES:
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException

        try:
            workbook = load_workbook(
                io.BytesIO(data), read_only=True, data_only=True
            )
        except (InvalidFileException, OSError, KeyError, ValueError) as exc:
            raise ValueError(f"Not a valid Excel file: {exc}") from exc
        except Exception as exc:  # zipfile.BadZipFile and similar
            raise ValueError(f"Not a valid Excel file: {exc}") from exc
        try:
            for sheet in workbook.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    yield row
        finally:
            workbook.close()
        return
    text = data.decode("utf-8-sig", errors="replace")
    yield from csv.reader(io.StringIO(text))


def import_holiday_data(data: bytes, filename: str, office: str, year: int | None = None,
                        source: str = "", dry_run: bool = False) -> dict:
    """Parse an Excel/CSV holiday calendar and upsert its holiday rows.

    Matrix files store each marked ``(date, office)`` under its own office label;
    flat files store ``(date, name)`` pairs under the *office* argument. ``year``
    filters rows by the date's year in both cases.
    """
    if not office or not str(office).strip():
        raise ValueError("An office location is required.")
    office = str(office).strip()[:100]
    raw_rows = list(rows_from_bytes(data, filename))
    matrix_entries = parse_matrix_rows(raw_rows, default_year=year)
    if matrix_entries is not None:
        targets = [
            (day, row_office[:100], name)
            for day, row_office, name in matrix_entries
            if year is None or day.year == year
        ]
        sample = [
            (day.isoformat(), f"{row_office}: {name}")
            for day, row_office, name in targets[:10]
        ]
    else:
        pairs = parse_rows(raw_rows, default_year=year)
        if year is not None:
            pairs = [(day, name) for day, name in pairs if day.year == year]
        targets = [(day, office, name) for day, name in pairs]
        sample = [(day.isoformat(), name) for day, name in pairs[:10]]

    summary = {
        "office": office,
        "parsed": len(targets),
        "created": 0,
        "updated": 0,
        "dry_run": dry_run,
        "sample": sample,
    }
    if dry_run or not targets:
        return summary

    from dashboard.models import HolidayCalendar

    for day, target_office, name in targets:
        _obj, created = HolidayCalendar.objects.using("default").update_or_create(
            date=day,
            office_location=target_office,
            defaults={"name": name[:200], "year": day.year, "source": source[:255]},
        )
        if created:
            summary["created"] += 1
        else:
            summary["updated"] += 1
    logger.info(
        "Holiday import for %s: %s parsed, %s created, %s updated",
        office, summary["parsed"], summary["created"], summary["updated"],
    )
    return summary


def cookie_header_from_file(path) -> str:
    """Build a Cookie header from a Netscape cookies.txt export."""
    cookies = []
    for line in open(path, "r", encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            cookies.append(f"{parts[5]}={parts[6]}")
    return "; ".join(cookies)


def download_holiday_calendar(url: str, cookie: str = "", timeout: int = 30):
    """Download the calendar file from ERIlink; returns ``(bytes, filename)``."""
    if not url:
        raise ValueError("No URL given (use --url or ERICSSON_HOLIDAY_URL).")
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "CR-Process-Automation/1.0",
            "Accept": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,"
            "application/vnd.ms-excel,text/csv,application/pdf,*/*",
        },
    )
    if cookie:
        request.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read()
            disposition = response.headers.get("Content-Disposition", "")
            filename = ""
            match = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", disposition)
            if match:
                filename = match.group(1).strip()
            if not filename:
                filename = url.split("?")[0].rsplit("/", 1)[-1] or "holidays.xlsx"
            return data, filename
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError(
                "ERIlink refused the download (login required). Pass a session "
                "cookie with --cookie/--cookie-file (or ERLINK_COOKIE), or "
                "download the file in your browser and import it with --file."
            ) from exc
        raise
