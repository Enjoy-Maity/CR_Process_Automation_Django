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

Accepted upload suffixes: ``.xlsx``/``.xlsm``/``.xltx``, ``.pdf`` and CSV (any
other suffix, including ``.csv`` or no suffix, is decoded as UTF-8-with-BOM CSV).
Legacy ``.xls`` is rejected with ``ValueError``. Office matrix columns are
mapped through ``office_mapping.canonical_office`` to canonical Team
Availability office (or region) labels and unmapped labels are stored with
normalised whitespace (``OFFICE_ALIASES`` is derived from
``CALENDAR_OFFICE_ALIASES`` for backwards compatibility). Only the first matrix
header is used; footnote/note cells
containing ``"please note"`` or ``"highlighted in orange"`` are ignored as
headers even though they contain words like "Holiday" (EGI PDF quirk).
``pdfplumber`` and ``openpyxl`` are imported lazily inside the row readers.

Imported by ``dashboard.Team.views`` (Team Availability file upload and
ERIlink download helpers), ``dashboard.management.commands.sync_holidays``
(CLI ``--file``/``--url`` import), and ``Tests.dashboard.test_holidays``.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import urllib.error
import urllib.request
from datetime import date, datetime

from dashboard.utils import office_mapping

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

# Backwards-compatible label -> canonical office dict, derived from the single
# source of truth in office_mapping (edit CALENDAR_OFFICE_ALIASES there instead).
# Column labels not listed in office_mapping are stored with cleaned whitespace.
OFFICE_ALIASES = {
    label: office
    for office, labels in office_mapping.CALENDAR_OFFICE_ALIASES.items()
    for label in labels
}


def _to_date(value, default_year: int | None = None):
    """Convert a spreadsheet/PDF cell value to a ``date``, or ``None``.

    ``datetime`` returns ``.date()``; ``date`` returns itself; ``None`` and
    blank strings return ``None``. Strings are tried against ``DATE_FORMATS``
    in order (so day-first ``%d/%m/%Y`` wins over ``%m/%d/%Y`` on ambiguous
    slash dates). Only when those fail and *default_year* is truthy are
    ``YEARLESS_FORMATS`` tried via ``strptime(text, fmt).replace(year=default_year)``.
    Note Python 3.14 ``strptime`` initially substitutes default year 1900
    (emitting a ``DeprecationWarning`` for yearless dates), so ``"29-Feb"``
    fails before ``replace`` and is skipped rather than resolved to a leap
    ``default_year``. Strings matching no format return ``None``.

    Args:
        value: Cell value (date/datetime/string/None).
        default_year: Optional year to apply to yearless strings such as
            ``"26-Dec"``.

    Returns:
        ``datetime.date`` instance or ``None``.
    """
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
    """Return True when *text* is blank or contains any ``HEADER_WORDS`` word.

    Uses case-insensitive substring matching (``holiday``, ``date``, ``name``,
    ``occasion``, ``occassion``, ``location``, ``office``), so phrases like
    ``"Holiday Name"`` or ``"Office Date"`` match.
    """
    lowered = text.strip().lower()
    return not lowered or any(word in lowered for word in HEADER_WORDS)


def parse_rows(rows, default_year: int | None = None) -> list:
    """Return sorted, deduplicated ``(date, name)`` pairs from flat rows.

    Fallback parser for non-matrix sheets/CSVs. Each row with fewer than 2
    non-empty cells (cells equal to ``None`` or ``""`` are dropped) is skipped.
    Within a row the first value parsing as a date (via ``_to_date``) becomes
    ``day`` and is not reused for the name; the first remaining ``str`` cell
    that is not itself a date and does not look like a header becomes ``name``
    (a text name column may precede or follow the date column). When several
    rows produce the same date, the last row's name wins.

    Args:
        rows: Iterable of row sequences (already loaded from bytes).
        default_year: Optional year for yearless date strings.

    Returns:
        List of ``(date, name)`` tuples sorted by date.
    """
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
    """Collapse whitespace in *value* to single spaces (``""`` for ``None``)."""
    return " ".join(str(value).split()) if value is not None else ""


def _canonical_office(label: str) -> str:
    """Map a sheet office column label to its canonical office/region label.

    Delegates to ``office_mapping.canonical_office``: whitespace is collapsed,
    known office and region aliases (case-insensitive) are mapped to their
    canonical label, and unknown labels are returned cleaned.
    """
    return office_mapping.canonical_office(label)


def _is_day_header(text: str) -> bool:
    """Return True for weekday column headers (``day``, ``days``, ``weekday``...)."""
    return _clean_label(text).lower() in ("day", "days", "weekday", "day of week")


def _is_date_header(text: str) -> bool:
    """Return True when the cleaned lowercase label contains ``"date"``."""
    return "date" in _clean_label(text).lower()


def _is_note_cell(text) -> bool:
    """Return True for footnote cells such as 'Please note- ... highlighted in orange'.

    Matches ``NOTE_MARKERS`` (``"please note"``, ``"highlighted in orange"``)
    case-insensitively as substrings.
    """
    lowered = _clean_label(text).lower()
    return any(marker in lowered for marker in NOTE_MARKERS)


def _is_occasion_header(text: str) -> bool:
    """Return True when a header cell names the holiday/occasion column.

    Excludes note cells first: EGI PDFs include a footnote mentioning
    "Holiday" and "highlighted in orange" on the header line, which must not
    be mistaken for an occasion or office header. Also accepts EGI's
    ``"Occassion"`` spelling (``occassion``/``occasions``) alongside exact
    ``"name"`` and substring matches of ``occasion``/``holiday``/``festival``.
    """
    lowered = _clean_label(text).lower()
    # Footnotes often contain the word "Holiday"; never treat them as headers.
    if _is_note_cell(lowered):
        return False
    return lowered in ("name", "occassion", "occasions") or any(
        word in lowered for word in ("occasion", "holiday", "festival")
    )


def _matrix_header(row):
    """Return ``(date_idx, occasion_idx, office_cols)`` if *row* is a matrix header.

    Iterates string cells, skipping blanks, note cells, day headers, date
    headers (first ``date_idx`` wins) and occasion headers (first
    ``occasion_idx`` wins). Every other non-blank string cell is treated as an
    office column ``{column_index: cleaned_label}``. Returns the triple only
    when at least one of ``date_idx``/``occasion_idx`` was found AND at least
    2 office columns were found (so a flat ``Date | Occasion | <one extra
    text column>`` export is not mistaken for a wide office matrix). Otherwise
    returns ``None``.

    Args:
        row: Raw row sequence of cell values.

    Returns:
        ``(date_idx, occasion_idx, office_cols)`` (either index may be ``None``)
        or ``None``.
    """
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
    """Return True when an office matrix cell carries an observation mark.

    ``None`` returns False. Strings are tested by ``bool(value.strip())`` so
    whitespace-only cells are unmarked (and ``"0"`` is a non-empty mark);
    non-string values use ``bool(value)`` (so numeric ``0``/``False`` are
    unmarked and ``1``/``True`` are marked).
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _matrix_occasion(row, date_idx, occasion_idx, office_cols, default_year):
    """Extract the holiday/occasion name from one matrix data row.

    Prefers a non-blank, non-date string in the ``occasion_idx`` column (when
    that index exists and is within *row*). Otherwise scans columns not in
    ``office_cols`` and not at ``date_idx``/``occasion_idx`` for the first
    non-blank string cell that is not a date, not a weekday name (``WEEKDAY_NAMES``)
    and not header-like (``_looks_like_header``). Returns cleaned label text
    or ``""`` when no occasion name can be found.

    Args:
        row: Matrix data row supporting ``len`` and integer indexing.
        date_idx: Date column index (or ``None``).
        occasion_idx: Preferred occasion column index (or ``None``).
        office_cols: Mapping of office column indices to labels.
        default_year: Year passed to ``_to_date`` for yearless values.

    Returns:
        Cleaned occasion name string, or ``""``.
    """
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

    Consumes *rows* as an iterator: rows before the first matrix header (and
    the header itself) are discarded, and all subsequent rows are interpreted
    using that single header - later header/side-table blocks are not treated
    as new matrices (only the first matrix header is used). Each data row must
    yield a valid date (at ``date_idx`` when set, else the first non-office /
    non-occasion date cell) and a non-empty occasion name, otherwise it is
    skipped. Office labels come from the header's ``office_cols`` and are
    canonicalised via ``_canonical_office``; duplicate names for the same
    ``(day, office)`` are not repeated when joined.

    Args:
        rows: Iterable of indexable row sequences (``len(row)`` and ``row[i]``
            must work; rows themselves are not re-iterated).
        default_year: Optional year for yearless date strings.

    Returns:
        Sorted list of ``(date, office, name)`` tuples, or ``None`` when no
        matrix header row is found.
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
    """Yield normalised table rows from an uploaded/exported PDF calendar.

    Imports ``pdfplumber`` lazily and opens ``data`` via ``io.BytesIO``. Yields
    one list per extracted table row across all pages and all tables, with
    string cells whitespace-collapsed (``" ".join(cell.split())``) and
    non-string cells (typically ``None``) passed through unchanged. Closes the
    PDF handle in ``finally``.

    Because this is a generator function, the PDF is not opened until the
    caller starts iterating.

    Args:
        data: Raw PDF file bytes.

    Yields:
        Lists of cells (``str`` or original non-string value).

    Raises:
        ValueError: Chained from the original exception when ``pdfplumber``
            cannot open *data* (raised on first iteration).
    """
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
    """Yield rows from an uploaded/exported Excel, CSV or PDF file.

    Dispatches on lowercase filename extension (``.`` + text after last dot):
    - ``.pdf``: delegates to ``rows_from_pdf`` (PDF table rows).
    - ``.xls``: raises ``ValueError`` (legacy binary ``.xls`` unsupported).
    - ``.xlsx``, ``.xlsm``, ``.xltx``: opens with ``openpyxl.load_workbook``
      (``read_only=True, data_only=True``) and yields ``values_only=True`` rows
      from every worksheet in workbook order, closing the workbook in
      ``finally``. Load failures (``InvalidFileException``, ``OSError``,
      ``KeyError``, ``ValueError``, ``BadZipFile`` and similar) are wrapped in
      ``ValueError``.
    - Any other extension (including ``.csv`` or no extension): decodes *data*
      as ``utf-8-sig`` with ``errors="replace"`` and yields ``csv.reader`` rows.

    This is a generator: parsing and any ``ValueError`` occur when iterated,
    not when the generator object is created.

    Args:
        data: Raw uploaded file bytes.
        filename: File name used only to determine the extension.

    Yields:
        Row tuples/lists of raw cell values.

    Raises:
        ValueError: For ``.xls`` files or unreadable/invalid Excel/PDF data.
    """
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
    """Parse an Excel/CSV/PDF holiday calendar and upsert its holiday rows.

    Matrix files store each marked ``(date, office)`` under its own office label;
    flat files store ``(date, name)`` pairs under the *office* argument. ``year``
    filters rows by the date's year in both cases (and also supplies
    ``default_year`` for parsing yearless dates).

    Layout is chosen by ``parse_matrix_rows``: when a matrix header is found,
    stored rows use each row's canonical matrix office label (the *office*
    argument is then used only for validation and ``summary["office"]``); in
    flat mode all stored rows use *office*. Rows are upserted on ``default``
    via ``HolidayCalendar.objects.using("default").update_or_create`` keyed by
    ``(date, office_location)`` with ``name[:200]``, ``year=day.year`` and
    ``source[:255]``. When ``dry_run=True`` (or nothing parsed after filtering),
    no database writes or DB model import occur.

    Args:
        data: Raw file bytes of the calendar.
        filename: Original filename (extension selects parser).
        office: Required target office for flat files (stripped, max 100 chars);
            must be non-blank even for matrix files.
        year: Optional year filter and yearless-date default year.
        source: Source label stored on rows (truncated to 255 chars).
        dry_run: When True, parse and count only; write nothing.

    Returns:
        Summary dict with keys ``office`` (stripped argument), ``parsed``
        (number of target tuples after year filtering), ``global`` (number of
        dates saved to the shared ``HolidayMaster`` calendar), ``created``,
        ``updated`` (both 0 on dry-run/no targets), ``dry_run`` and ``sample``
        (up to 10 ``(iso_date, label)`` tuples, ``label`` being
        ``"office: name"`` in matrix mode or ``name`` in flat mode).

    Raises:
        ValueError: If *office* is blank, filename ends in ``.xls``, or the
            Excel/PDF bytes cannot be parsed.
    """
    if not office or not str(office).strip():
        raise ValueError("An office location is required.")
    office = str(office).strip()[:100]
    raw_rows = list(rows_from_bytes(data, filename))
    # Every parsed date is also stored in the shared HolidayMaster table, so
    # the uploaded calendar applies to every user regardless of office.
    global_pairs = parse_rows(raw_rows, default_year=year)
    if year is not None:
        global_pairs = [(day, name) for day, name in global_pairs if day.year == year]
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
        "global": len(global_pairs),
        "created": 0,
        "updated": 0,
        "dry_run": dry_run,
        "sample": sample,
    }
    if dry_run or (not targets and not global_pairs):
        return summary

    from dashboard.models import HolidayCalendar, HolidayMaster

    # Shared calendar first: one row per date, visible to all users.
    for day, name in global_pairs:
        HolidayMaster.objects.using("default").update_or_create(
            date=day,
            defaults={"name": name[:200], "year": day.year, "source": source[:255]},
        )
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
        "Holiday import for %s: %s parsed, %s global, %s created, %s updated",
        office, summary["parsed"], summary["global"], summary["created"], summary["updated"],
    )
    return summary


def cookie_header_from_file(path) -> str:
    """Build a Cookie header string from a Netscape ``cookies.txt`` export.

    Reads *path* as UTF-8 (``errors="replace"``), strips each line, skips empty
    lines and lines starting with ``#`` (comment lines and ``#HttpOnly_``
    prefixed rows are both skipped), and for lines with at least 7 tab-separated
    fields emits ``name=value`` from columns 6 and 7 (0-based 5 and 6).

    Args:
        path: Path to the cookies file (``str`` or path-like).

    Returns:
        ``"; "``-joined cookie pairs (``""`` when no cookie rows matched).

    Raises:
        OSError: If the file cannot be opened or read.
    """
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
    """Download the calendar file from ERIlink; return ``(bytes, filename)``.

    Sends an HTTP GET via ``urllib.request.urlopen`` with a custom User-Agent,
    an Accept header covering Excel/CSV/PDF, and optional ``Cookie`` header when
    *cookie* is non-empty. Filename is taken from ``Content-Disposition``
    (regex matches ``filename=`` or ``filename*=UTF-8''...`` without decoding
    RFC 5987 percent-encoding), falling back to the last non-empty URL path
    segment before ``?`` or ``"holidays.xlsx"``.

    Args:
        url: ERIlink download URL (required, non-empty).
        cookie: Optional raw Cookie header value (e.g. from
            :func:`cookie_header_from_file`).
        timeout: Socket timeout in seconds for ``urlopen``.

    Returns:
        Tuple ``(data_bytes, filename_str)``.

    Raises:
        ValueError: If *url* is empty, or on HTTP 401/403 (wrapped with login /
            ``--cookie`` instructions and chained from ``HTTPError``).
        urllib.error.HTTPError: Re-raised for non-401/403 HTTP errors.
        urllib.error.URLError: Propagated for connection/timeout failures.
    """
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
