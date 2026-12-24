"""Import the Ericsson holiday calendar (Excel/CSV) into ``HolidayCalendar``.

The ERIlink export layout is not fixed, so the parser is tolerant: for every
row it looks for the first cell that parses as a date and the first remaining
text cell that looks like a holiday name (header rows are skipped).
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
HEADER_WORDS = ("holiday", "date", "name", "occasion", "location", "office")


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


def rows_from_bytes(data: bytes, filename: str = ""):
    """Yield rows from an uploaded/exported Excel or CSV file."""
    suffix = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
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
    """Parse an Excel/CSV holiday calendar and upsert it for *office*."""
    if not office or not str(office).strip():
        raise ValueError("An office location is required.")
    office = str(office).strip()[:100]
    pairs = parse_rows(rows_from_bytes(data, filename), default_year=year)
    if year is not None:
        pairs = [(day, name) for day, name in pairs if day.year == year]

    summary = {
        "office": office,
        "parsed": len(pairs),
        "created": 0,
        "updated": 0,
        "dry_run": dry_run,
        "sample": [(day.isoformat(), name) for day, name in pairs[:10]],
    }
    if dry_run or not pairs:
        return summary

    from dashboard.models import HolidayCalendar

    for day, name in pairs:
        _obj, created = HolidayCalendar.objects.using("default").update_or_create(
            date=day,
            office_location=office,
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
            "application/vnd.ms-excel,text/csv,*/*",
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
