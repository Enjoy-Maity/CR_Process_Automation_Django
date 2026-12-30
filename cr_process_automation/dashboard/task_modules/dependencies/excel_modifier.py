"""Openpyxl in-memory worksheet editing and styling for CR/NIAM workbooks.

Wraps an openpyxl ``Workbook``/``Worksheet`` in memory so task code can append
rows, add or set cells by header name, search rows/cells, apply Ericsson Hilda
styling and value-based fills, and convert the sheet to a DataFrame or Markdown.

Who imports it:
- ``dashboard.task_modules.cr_hygiene_checks.tasks``
- ``dashboard.task_modules.bpms_cr_hygiene_checks.tasks``
- ``dashboard.task_modules.mop_attachment_approvals.tasks``
- ``dashboard.task_modules.niam_ticket_generation.tasks``
(also patched as ``ExcelModifier`` in ``Tests/dashboard/test_dashboard.py``).

Key constraints:
- Excel edits happen IN MEMORY on the openpyxl workbook. Nothing is persisted
  by mutator helpers until ``save()`` is called - explicitly, or implicitly by
  ``normal_styler()``, ``special_styler()`` and ``to_df()`` when ``not_to_save``
  is left ``False`` (default).
- Exception during ``__init__``: when ``dataframe`` is supplied, pandas
  ``ExcelWriter`` first writes ``sheet_name`` to disk (append/replace mode if the
  file exists, write mode otherwise), and only afterwards is the workbook loaded
  into openpyxl. Later in-memory changes do not touch that initial file until saved.
- ``save()`` closes the openpyxl workbook and runs ``del self.workbook``; a second
  ``save()`` then raises ``AttributeError`` (``self.worksheet`` still references
  the closed in-memory sheet for read-only inspection).
- On Windows, writing/saving fails with ``PermissionError`` if Excel or another
  process holds a lock on the file.
"""


import os
from numpy._core.numerictypes import str_
import pandas as pd
from functools import singledispatchmethod
from typing import AnyStr, List, Optional, Dict, Tuple
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter, column_index_from_string


class ExcelModifier:
    """Stateful openpyxl wrapper around one worksheet of a workbook file.

    Detects ``header_row`` and ``header_column`` from the first non-empty cell and
    maintains ``self.rows`` and ``self.columns`` counters alongside cell edits.
    Provides shared styling attributes (medium black border, centered alignment,
    ``Ericsson Hilda`` 14pt bold white header font and 11pt normal font) and uses
    ``functools.singledispatchmethod`` for row/value/header helper overloads.

    Attributes:
        workbook: Openpyxl ``Workbook`` until ``save()`` deletes it, else ``None``.
        workbook_to_be_saved: Target path used by ``save()``.
        worksheet: Target openpyxl ``Worksheet`` (``None`` if file absent at init).
        rows, columns: Tracked row and column extents (1-based max indices).
        header_row, header_column: 1-based coordinates of the detected header anchor.
        headers: Cached header tuple from ``get_headers()`` (``None`` until fetched).

    Notes:
        Counter attributes are updated only by specific helpers; callers passing
        explicit row numbers or column indices can make them diverge from the
        sheet's true extent.
    """
    def __init__(
        self,
        workbook_path,
        sheet_name: str,
        dataframe: Optional[pd.DataFrame] = None,
        index_required: Optional[bool] = False,
        wrap_text: Optional[bool] = False,
    ):
        """Initialize the modifier, optionally write a DataFrame and load the worksheet.

        Workbook loading:
        - If ``dataframe`` is not ``None``, writes it to ``workbook_path`` via pandas
          ``ExcelWriter`` (``mode="a", if_sheet_exists="replace"`` when file exists,
          ``mode="w"`` otherwise) with ``sheet_name`` and ``index=index_required``.
        - If ``workbook_path`` exists on disk afterwards, loads it with
          ``load_workbook(..., read_only=False)``, binds ``self.worksheet = self.workbook[sheet_name]``
          and runs ``first_row_finder_for_header()``.
        - If ``workbook_path`` does not exist and no ``dataframe`` was written, leaves
          ``self.workbook`` and ``self.worksheet`` as ``None`` (call ``get_headers()``
          only after handling that; it raises ``RuntimeError`` on ``None`` worksheet).

        Args:
            workbook_path: Path (str or PathLike) to the Excel ``.xlsx`` file.
            sheet_name (str): Worksheet title to open or write.
            dataframe (pd.DataFrame | None): Optional frame persisted to disk first.
            index_required (bool | None): Passed as ``index`` to ``DataFrame.to_excel``.
            wrap_text (bool | None): Sets ``wrap_text`` on the shared ``self.alignment``.

        Raises:
            KeyError: If the file exists on disk but does not contain ``sheet_name``
                (closes workbook before raising, chaining original ``KeyError``).
            PermissionError: If the target path is locked by Excel or another process.
        """
        self.workbook = None
        self.workbook_to_be_saved = workbook_path

        # DataFrame is written to disk via pandas first, then reloaded below.
        if dataframe is not None:
            excel_writer = None
            if os.path.exists(str(workbook_path)):
                excel_writer = pd.ExcelWriter(
                    str(workbook_path),
                    engine="openpyxl",
                    mode="a",
                    if_sheet_exists="replace",
                )

            else:
                excel_writer = pd.ExcelWriter(
                    str(workbook_path),
                    engine="openpyxl",
                    mode="w",
                )

            if excel_writer:
                dataframe.to_excel(
                    excel_writer, sheet_name=sheet_name, index=index_required
                )
                # excel_writer.close()
                excel_writer.close()
                del excel_writer

        self.worksheet = None
        self.columns = None
        self.rows = None
        self.header_row = None
        self.header_column = None
        self.headers = None
        self.all_values = None

        self.side = Side(style="medium", color="000000")
        self.border = Border(
            left=self.side, right=self.side, top=self.side, bottom=self.side
        )
        self.fill = None
        self.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=wrap_text
        )
        self.header_font = Font(
            name="Ericsson Hilda", bold=True, size=14, color="FFFFFF"
        )
        self.normal_font = Font(name="Ericsson Hilda", size=11)

        if os.path.exists(workbook_path):
            self.workbook = load_workbook(workbook_path, read_only=False)
            try:
                self.worksheet = self.workbook[sheet_name]
            except KeyError as exc:
                self.workbook.close()
                self.workbook = None
                raise KeyError(
                    f"Worksheet '{sheet_name}' was not found in "
                    f"'{workbook_path}'."
                ) from exc
            self.columns = self.worksheet.max_column
            self.rows = self.worksheet.max_row
            self.header_row, self.header_column = self.first_row_finder_for_header()

    def first_row_finder_for_header(self):
        """Find the 1-based ``(row, column)`` of the top-left non-empty cell.

        Returns ``(1, 1)`` immediately when the sheet dimension is ``'A1:A1'`` and ``A1``
        is ``None`` (empty sheet). Otherwise scans rows from 1 to ``self.rows`` for the
        first non-``None`` cell value (prints ``self.rows`` to stdout). Does not strip
        whitespace-only strings - only ``None`` counts as empty.

        Returns:
            tuple[int, int]: ``(header_row, header_column)``.

        Raises:
            UnboundLocalError: When row 1 contains no non-``None`` cell, ``j`` finishes
                above ``self.columns`` and is never reset to 1 for subsequent rows, so
                the outer loop never enters ``while j <= self.columns`` and ``header_row``
                stays unbound.
        """
        print(f"{self.rows =}")
        
        if self.worksheet.calculate_dimension() == 'A1:A1' and self.worksheet['A1'].value is None:
            print("The sheet is empty")
            return 1,1

        i = 1
        j = 1
        breaker = False
        while i <= self.rows:
            # j is not reset per outer row: a blank row 1 leaves header_row unbound.
            while j <= self.columns:
                if self.worksheet.cell(row=i, column=j).value is not None:
                    header_row = i
                    header_column = j
                    breaker = True
                    break
                j += 1
            if breaker:
                break
            i += 1
        return header_row, header_column

    def column_width_adjuster(self):
        """Adjust worksheet column widths from content length and font metrics.

        Scans rows ``header_row .. self.rows`` and columns ``header_column .. self.columns``.
        Required width is ``len(str(value).strip()) * (font_size / 11) * bold_factor``
        where ``bold_factor`` is 1.45 for bold cells, else 1.3. First scanned row (``header_row``) estimates append directly to ``col_width``; later rows update a computed index capped at 50.
        Finally adds +3 padding to widths still below 50 and writes each width into
        ``worksheet.column_dimensions[letter].width``.

        Quirks (kept unchanged):
        - ``None`` cells stringify to ``"None"`` (length 4).
        - Later-row index formula ``self.columns - (total_columns + j)`` evaluates to
          ``-j`` when ``header_column == 1`` (and is offset whenever ``header_column > 1``),
          so later-row updates can modify ``col_width`` from the end rather than by
          matching column position; first-scanned-row entries are also never capped at 50.

        Returns:
            None (mutates worksheet column dimensions in memory only).
        """
        col_width = []
        default_font_size = 11

        i = self.header_row
        # print(f"{self.rows =}")

        total_columns = self.columns - self.header_column + 1

        while i <= self.rows:
            # print(f"{i = }")
            j = self.header_column
            while j <= self.columns:
                # print(f"{j = }")
                # print(f"{str(self.worksheet.cell(row=i, column=j).value) = }")

                cell_content_size = len(str(self.worksheet.cell(row=i, column=j).value).strip())
                cell = self.worksheet.cell(row=i, column=j)
                current_font_size = cell.font.size if cell.font and cell.font.size else default_font_size
                scaling_factor = current_font_size / default_font_size
                bold_multiplier = 1.45 if cell.font and cell.font.bold else 1.3
                required_size = (cell_content_size * scaling_factor * bold_multiplier)
                # print(f"{required_size =}")

                if len(col_width) < total_columns:

                    col_width.append(
                        required_size
                    )
                else:
                    # Index formula yields negative offsets here (counts from end of col_width).
                    list_index_to_be_updated = self.columns - (total_columns + j)
                    # print(f"{list_index_to_be_updated =}")
                    col_width[list_index_to_be_updated] = min(
                        max(col_width[list_index_to_be_updated], required_size), 50
                    )
                    # print(f"{col_width[list_index_to_be_updated] =}")

                j += 1
            i += 1

        i = 0
        while i < len(col_width):
            if col_width[i] < 50:
                col_width[i] += 3
            i += 1

        j = self.header_column
        while j <= self.columns:
            self.worksheet.column_dimensions[get_column_letter(j)].width = col_width[
                j - self.header_column
            ]
            j += 1
    
    def new_column_maker(self, column_name: str, column_index: int|None = None):
        """Write a new header label on ``header_row`` if it is not already present.

        Ensures ``self.headers`` is populated via ``get_headers()`` first. When
        ``self.headers`` is ``None`` or ``column_name`` is not in it, writes ``column_name``
        at ``(self.header_row, column_index)``, increments ``self.columns`` by 1 and
        refreshes ``self.headers``. Does NOT insert blank cells into existing columns
        (``insert_cols`` is commented out), so an explicit ``column_index`` overlapping an
        existing column overwrites its header while still incrementing ``self.columns``.

        Args:
            column_name (str): Header text to add (not stripped here).
            column_index (int | None): Target 1-based column index; defaults to column 1
                when dimension is ``'A1:A1'`` (also resets ``self.columns = 1``) and to
                ``self.columns + 1`` otherwise.

        Returns:
            None
        """
        if column_index is None:
            if self.worksheet.calculate_dimension() == 'A1:A1':
                column_index = 1
                self.columns = 1
            else:
                column_index = self.columns + 1
        
        # self.worksheet.insert_cols(column_index)
        if self.headers is None:
            _ = self.get_headers()
        
        if (self.headers is None) or (column_name not in self.headers):
            self.worksheet.cell(row=self.header_row, column=column_index).value = column_name
            self.columns += 1
            _ = self.get_headers()
    
    @singledispatchmethod
    def new_row_maker(self, values: pd.Series | List[AnyStr] | List[List[AnyStr]] | pd.DataFrame):
        """Append row values to the end of the worksheet (generic singledispatch base).

        Default overload used for types without a specific registration (e.g. ``tuple``).
        Delegates ``list``, ``pd.Series`` and ``pd.DataFrame`` to registered overloads.

        Args:
            values: Value passed to ``self.worksheet.append(values)``.

        Returns:
            None (increments ``self.rows`` by 1).
        """
        self.worksheet.append(values)
        self.rows += 1

    @new_row_maker.register(list)
    def _(self, values: list):
        """Append one list row or multiple row lists (``list`` overload of ``new_row_maker``).

        If ``values`` is non-empty and ``values[0]`` is a ``list`` or ``tuple``, appends
        each element as its own worksheet row; otherwise appends ``values`` as one row.
        Increments ``self.rows`` once per appended row. Empty list ``[]`` appends one
        empty row via ``append([])``.

        Args:
            values (list): Flat row values or nested list of rows.

        Returns:
            None
        """
        if values and isinstance(values[0], (list, tuple)):
            # This is a list of rows
            for value in values:
                self.worksheet.append(value)
                self.rows += 1
        else:
            # This is a single row
            self.worksheet.append(values)
            self.rows += 1

    @new_row_maker.register(pd.Series)
    def _(self, values: pd.Series):
        """Append a pandas Series as a single row (``pd.Series`` overload of ``new_row_maker``).

        Converts ``values`` with ``tolist()`` before calling ``worksheet.append`` and
        increments ``self.rows`` by 1. Index labels of the Series are not written.

        Args:
            values (pd.Series): Row values to append.

        Returns:
            None
        """
        self.worksheet.append(values.tolist())
        self.rows += 1

    @new_row_maker.register(pd.DataFrame)
    def _(self, values: pd.DataFrame):
        """Append all rows of a pandas DataFrame (``pd.DataFrame`` overload of ``new_row_maker``).

        Iterates ``values.values`` in positional row/column order (ignores DataFrame index
        and column names) and appends each row as a Python ``list`` to the worksheet.
        Increments ``self.rows`` by 1 per row. Writes data only - call ``new_column_maker``
        separately if headers are needed.

        Args:
            values (pd.DataFrame): DataFrame whose rows should be appended.

        Returns:
            None
        """
        for value in values.values:
            self.worksheet.append(list(value))
            self.rows += 1

    @singledispatchmethod
    def blank_column_name_delete(self, column_index: int):
        """Delete a worksheet column and refresh column count and cached headers.

        Calls ``worksheet.delete_cols(column_index)`` (shifts all columns to its right one
        position left immediately), decrements ``self.columns`` by 1 and refreshes
        ``self.headers`` via ``get_headers()``. Decorated with ``@singledispatchmethod``
        but only the base ``int`` implementation exists.

        Args:
            column_index (int): 1-based column position to delete.

        Returns:
            None
        """
        self.worksheet.delete_cols(column_index)
        self.columns -= 1
        _ = self.get_headers()
    
    @singledispatchmethod
    def value_adder(self, row:int, column:int, value: AnyStr):
        """Set cell ``(row, column)`` to ``value`` by numeric coordinates (base overload).

        Dispatched when the first argument after ``self`` (``row``) is an ``int``
        (the base signature's dispatch type). Does not create headers, does not update
        ``self.rows``, and does not save the workbook.

        Args:
            row (int): 1-based row index.
            column (int): 1-based column index.
            value (AnyStr): Value to store in the cell.

        Returns:
            None
        """
        self.worksheet.cell(row=row, column=column).value = value
        
    
    @value_adder.register
    def _(self, header: str, value: AnyStr, row: int|None = None):
        """Set a cell by header name, auto-creating the column if needed (``str`` overload).

        Dispatched when first argument ``header`` is a ``str``. Strips ``header`` for
        lookup; if not present in ``self.headers`` (or ``self.headers`` is ``None``),
        appends it via ``new_column_maker`` first. Finds the column by scanning
        ``header_column .. header_column + self.columns - 1`` comparing stripped header
        strings.

        Args:
            header (str): Column header name (whitespace-stripped for matching).
            value (AnyStr): Value to write into the target cell.
            row (int | None): 1-based row to write. When ``None``, writes at
                ``self.rows + 1`` and increments ``self.rows``. When given, writes at
                ``row`` without updating ``self.rows`` (so ``row > self.rows`` can leave
                ``self.rows`` stale).

        Returns:
            None

        Side effects / quirks:
            After writing, scans header columns ``self.header_column .. self.columns``
            and deletes any column whose header string is ``'None'`` or ``''`` via
            ``blank_column_name_delete``. Deleting in place while incrementing ``i``
            skips adjacent blank-header columns and mutates the loop upper bound's basis.
        """
        if self.headers is None:
            _ = self.get_headers()
        
        # print(f"{(str(header).strip() not in self.headers) = }")
        
        if (self.headers is None) or (str(header).strip() not in self.headers):
            # print(self.headers)
            self.new_column_maker(str(header).strip())
        
        if row is None:
            i = 0
            while i < self.columns:
                if str(self.worksheet.cell(row=self.header_row, column=self.header_column + i).value).strip() == str(header).strip():
                    self.worksheet.cell(row=self.rows + 1, column=self.header_column + i).value = value
                    self.rows += 1
                    break
                i += 1
        else:
            i = 0
            while i < self.columns:
                if str(self.worksheet.cell(row=self.header_row, column=self.header_column + i).value).strip() == str(header).strip():
                    self.worksheet.cell(row=row, column=self.header_column + i).value = value
                    break
                i += 1
        
        # Deleting headers in place shifts later columns left while i advances.
        for i in range(self.header_column, self.columns + 1):
            if str(self.worksheet.cell(row=self.header_row, column=i).value).strip() in  ['None', '']:
                self.blank_column_name_delete(i)
            
            
    def get_headers(self):
        """Read and cache the header row tuple from ``self.worksheet``.

        Slices ``iter_rows`` over ``min_row=max_row=self.header_row`` and columns
        ``header_column .. self.columns`` with ``values_only=True`` and stores the first
        row tuple in ``self.headers``. Does NOT strip whitespace or convert ``None``
        values; when dimension is ``'A1:A1'`` returns ``None`` without changing ``self.headers``.

        Returns:
            tuple | None: Tuple of header cell values, or ``None`` if the sheet's
                calculated dimension is ``'A1:A1'``.

        Raises:
            RuntimeError: If ``self.worksheet`` is ``None`` (file missing at init or sheet
                failed to load), with ``workbook_to_be_saved`` in the message.
        """
        if self.worksheet is None:
            # Callers used to get an opaque ``AttributeError: 'NoneType'``
            # here when the workbook was missing or the sheet name was wrong.
            raise RuntimeError(
                "ExcelModifier has no worksheet for "
                f"'{self.workbook_to_be_saved}'. The file or sheet is missing."
            )
        if self.worksheet.calculate_dimension() == 'A1:A1':
            return None
        else:
            self.headers = list(self.worksheet.iter_rows(
                min_row=self.header_row, 
                max_row=self.header_row, 
                min_col=self.header_column, 
                max_col=self.columns,
                values_only=True
            ))[0]
        
        return self.headers
            
    @singledispatchmethod
    def get_data(self, row: int, column: int):
        """Return cell value at ``(row, column)`` (base overload, normally shadowed).

        Intended to read a cell by numeric column index. In practice on standard Python
        ``singledispatchmethod``, ``@get_data.register`` below also annotates its first
        argument as ``row: int``, so it registers under ``int`` and REPLACES this base
        method for all calls whose first argument is an ``int`` (both ``get_data(r, c)``
        and ``get_data(r, header_str)`` have an ``int`` ``row``).

        Args:
            row (int): 1-based row index (also the singledispatch dispatch argument).
            column (int): 1-based column index (unused when shadowed by overload).

        Returns:
            Cell ``.value`` when base runs; in practice calls dispatch to the header
            overload below.
        """
        # print(self.worksheet.title)
        # print(self.worksheet.cell(row=self.header_row, column=column).value)
        # print(self.worksheet.cell(row=row, column=column).value)
        return self.worksheet.cell(row=row, column=column).value

    # Registers on first param (row: int), shadowing base for int calls.
    @get_data.register
    def _(self, row: int, header: AnyStr):
        """Return value in ``row`` under the matching column ``header`` (registered overload).

        Registered for ``int`` first arguments because ``singledispatchmethod`` dispatches
        on ``row`` (the first parameter, annotated ``int``). Consequently this overload
        handles BOTH ``get_data(row, "Header")`` and ``get_data(row, 2)`` - for an integer
        second argument it searches for a header string ``"2"`` and normally returns ``None``.

        Scans ``i`` from 0 to ``self.columns - 1`` at column ``self.header_column + i``
        using stripped string equality on non-``None`` header cells.

        Args:
            row (int): 1-based worksheet row (first argument, determines dispatch).
            header (AnyStr): Header name to match (compared as ``str(header).strip()``).

        Returns:
            Cell value of the first matching column, or ``None`` if no header matches.
        """
        i = 0
        while i < self.columns:
            header_cell_value = self.worksheet.cell(row=self.header_row, column=self.header_column + i).value
            # print(self.worksheet.title)
            # print(f"{header_cell_value = }")
            
            if header_cell_value is not None and str(header_cell_value).strip() == str(header).strip():
                return self.worksheet.cell(row=row, column=self.header_column + i).value
            i += 1
        return None
    
    # def add_column(self, header: str):
    #     self.workbook_to_be_saved.cell(self.header_row, self.columns + 1).value = header
    #     self.columns += 1
    
    def get_row_based_on_value(self, header: str, value: str) -> int|None:
        """Find the 1-based row number of the first data row matching ``header`` and ``value``.

        Finds the first header cell whose stripped string equals ``header`` (``header``
        itself is NOT stripped), then scans rows ``header_row + 1 .. self.rows`` comparing
        ``str(cell.value).strip()`` against ``str(value)`` (not stripped on ``value``).

        Args:
            header (str): Exact column header label to match.
            value (str): Target cell value (coerced via ``str(value)``).

        Returns:
            int | None: 1-based row index of first match, or ``None``.
        """
        value = str(value)
        i = self.header_column
        while i <= self.columns:
            if str(self.worksheet.cell(self.header_row, i).value).strip() == header:
                j = self.header_row + 1
                while j <= self.rows:
                    if str(self.worksheet.cell(j, i).value).strip() == value:
                        return j
                    j += 1
            i += 1
        return None

    
    def get_row_based_on_multi_column_values_and_header(self, header_values_dict: Dict[str, List[str]]) -> int|None:
        """Find the first data row matching all header-to-allowed-values conditions.

        Iterates rows ``header_row + 1 .. self.rows`` and keeps the first row where, for
        every ``(header, value_list)`` item, ``self.get_data(i, header)`` is in ``value_list``
        (exact Python ``in`` membership via the header-based ``get_data`` overload).

        Args:
            header_values_dict (Dict[str, List[str]]): Mapping of column header to list of
                acceptable cell values.

        Returns:
            int | None: 1-based row index of first matching row, or ``None``. An empty
                ``header_values_dict`` makes ``all([])`` True and returns ``header_row + 1``.
        """
        for i in range(self.header_row + 1, self.rows + 1):
            if all([self.get_data(i, header) in value_list for header, value_list in header_values_dict.items()]):
                return i
        return None
    
    
    def get_cell_based_on_value(self, header: str|int, value: str) -> Tuple[int|None, int|None]:
        """Find the ``(row, column)`` coordinates of the first cell matching ``value`` under ``header``.

        If ``header`` is a ``str``, resolves it to a 1-based column number via
        ``self.column_index(header)`` (exact case-sensitive match against ``self.headers``).
        Scans rows ``header_row + 1 .. self.rows`` comparing non-``None`` cell values via
        ``str(cell_value).strip() == str(value).strip()``.

        Args:
            header (str | int): Header name or direct 1-based column index.
            value (str): Value to match (whitespace-stripped on both sides).

        Returns:
            Tuple[int | None, int | None]: ``(row, column)`` of the first match, or
                ``(None, None)`` when the header is unknown or no cell matches.
        """
        value = str(value).strip()
        if isinstance(header, str):
            header = self.column_index(header)
        
        if header is None:
            return None, None
            
        i = self.header_row + 1
        while i <= self.rows:
            cell_value = self.worksheet.cell(i, header).value
            if cell_value is not None and str(cell_value).strip() == value:
                return i, header
            i +=1
        
        return None, None

        
    def normal_styler(self, not_to_save: bool = False):
        """Apply standard Ericsson styling, auto-adjust column widths and optionally save.

        Header row (``header_row``, columns ``header_column..columns``): blue ``3333FF``
        solid fill, white bold 14pt ``Ericsson Hilda`` font, medium black border and shared
        centered alignment. Data rows (``header_row + 1 .. rows``): ``Ericsson Hilda`` 11pt
        normal font, medium black border and shared alignment. Then runs
        ``column_width_adjuster()`` and calls ``self.save()`` unless ``not_to_save=True``.

        Args:
            not_to_save (bool): When True, keep changes in memory without saving/closing.

        Returns:
            None
        """
        self.fill = PatternFill(
            start_color="3333FF", end_color="3333FF", fill_type="solid"
        )
        i = self.header_column
        while i <= self.columns:
            self.worksheet.cell(row=self.header_row, column=i).fill = self.fill
            self.worksheet.cell(
                row=self.header_row, column=i
            ).alignment = self.alignment
            self.worksheet.cell(row=self.header_row, column=i).font = self.header_font
            self.worksheet.cell(row=self.header_row, column=i).border = self.border
            i += 1

        i = self.header_row + 1
        while i <= self.rows:
            j = self.header_column
            while j <= self.columns:
                self.worksheet.cell(row=i, column=j).alignment = self.alignment
                self.worksheet.cell(row=i, column=j).border = self.border
                self.worksheet.cell(row=i, column=j).font = self.normal_font
                j += 1
            i += 1

        self.column_width_adjuster()
        
        if not not_to_save:
            self.save()
    
    def to_df(self, not_to_save: bool = False) -> pd.DataFrame:
        """Convert the worksheet from ``header_row`` into a pandas DataFrame and optionally save.

        Reads rows ``header_row .. self.rows`` and columns ``header_column .. self.columns``
        with ``values_only=True``. Pops leading rows where every cell is ``None`` (handles
        blank pre-header rows inside the slice), then uses the first remaining row as
        DataFrame columns and the rest as data rows (or an empty frame with those columns
        when no data rows remain).

        Args:
            not_to_save (bool): When True, skip ``self.save()`` (does NOT close workbook).
                Defaults to False, so calling ``to_df()`` alone saves and closes workbook.

        Returns:
            pd.DataFrame: DataFrame built from the worksheet cells (``values_only``).
        """
        df = None
        data = list(self.worksheet.iter_rows(
            min_row=self.header_row,
            max_row=self.rows,
            min_col=self.header_column,
            max_col=self.columns,
            values_only=True
        ))
        if not data:
            df = pd.DataFrame()

        # 2. Cleanup: If there are rows that contain only None (but were 'touched' in Excel)
        while data and all(cell is None for cell in data[0]):
            data.pop(0)

        # 3. Create DataFrame
        # Use the first identified non-empty row as headers
        if len(data) > 1:
            df = pd.DataFrame(data[1:], columns=data[0])
        else:
            df = pd.DataFrame(columns=data[0]) if data else pd.DataFrame()
            
        if not not_to_save:
            self.save()
        
        return df

    def to_markdown(self) -> str:
        """Render the worksheet contents as a Markdown table string.

        Calls ``self.to_df(True).to_markdown()`` with ``not_to_save=True``, so the workbook
        is NOT saved or closed by this method.

        Returns:
            str: Markdown-formatted table (requires ``tabulate`` via pandas ``to_markdown``).
        """
        return self.to_df(True).to_markdown()

    
    def get_all_the_values_in_cell(self):
        """Cache a lazy iterator over all data rows on ``self.all_values``.

        Stores ``worksheet.iter_rows(min_row=header_row + 1, max_row=self.rows,
        min_col=self.header_column, max_col=self.columns, values_only=True)`` on
        ``self.all_values``. The stored value is an openpyxl row iterator (not a list):
        it is single-pass and yields tuples of cell values.

        Returns:
            None
        """
        self.all_values = self.worksheet.iter_rows(
            min_row=self.header_row+1,
            max_row=self.rows,
            min_col=self.header_column,
            max_col=self.columns,
            values_only=True
        )
    
    def get_all_values_in_a_column(self, header: str):
        """Collect all data-row values under a given header name.

        Ensures ``self.headers`` is loaded via ``get_headers()`` when falsy, verifies
        ``header in self.headers`` (exact match) and then appends ``worksheet.cell(i,
        self.column_index(header)).value`` for ``i`` from ``header_row + 1`` to ``self.rows``.
        Includes ``None`` values for blank cells.

        Args:
            header (str): Header label exactly matching an entry in ``self.headers``.

        Returns:
            list: Cell values for every data row (empty list if header not found).
        """
        all_values_in_column = []
        if not self.headers:
            self.get_headers()
        
        if (self.headers is not None) and (header in self.headers):
            i = self.header_row + 1
            while i <= self.rows:
                all_values_in_column.append(self.worksheet.cell(i, self.column_index(header)).value)
                i += 1
        
        return all_values_in_column
        
    
    def column_index(self, header: str) -> int|None:
        """Resolve a header label to its 1-based worksheet column index.

        Strips leading/trailing whitespace from ``header``, refreshes ``self.headers``
        via ``get_headers()`` if ``self.headers`` is falsy, and returns
        ``self.headers.index(header) + self.header_column`` (exact case-sensitive match).

        Args:
            header (str): Header label (stripped before lookup).

        Returns:
            int | None: 1-based column number, or ``None`` if header is absent.
        """
        header = header.strip()
        if not self.headers:
            self.headers = self.get_headers()
        if (self.headers is not None) and (header in self.headers):
            return self.headers.index(header) + self.header_column
        return None
    

    def row_index(self, value: str) -> int|None:
        """Find the first data row containing a cell matching ``value``.

        Scans rows ``header_row + 1 .. self.rows`` (outer loop) and columns
        ``header_column .. self.columns`` (inner loop) for
        ``str(cell.value).strip() == value.strip()``. ``None`` cells become string ``"None"``.

        Args:
            value (str): Value text to search for (``value.strip()`` is used).

        Returns:
            int | None: 1-based row index of first match, or ``None``.
        """
        value=value.strip()
        i = self.header_row + 1
        j = self.header_column
        while i <= self.rows:
            while j <= self.columns:
                if str(self.worksheet.cell(i, j).value).strip() == value:
                    return i
                j += 1
            i +=1
        
        return None

    
    def colorizer_based_on_value_and_header(self, header: str, value: str, color: str):
        """Fill the first cell matching ``header`` and ``value`` with a solid color.

        Strips ``header``, ``value`` and ``color``, locates the cell via
        ``get_cell_based_on_value(header, value)`` and applies a solid ``PatternFill``
        with ``start_color=color, end_color=color`` when both row and column are truthy.
        Does not style other rows and does not save the workbook.

        Args:
            header (str): Column header name (or passed to ``column_index`` when str).
            value (str): Cell text to match in that column.
            color (str): RGB hex fill string accepted by openpyxl (e.g. ``"FF0000"``).

        Returns:
            None
        """
        header = header.strip()
        value = value.strip()
        color = color.strip()
        
        row, column = self.get_cell_based_on_value(header, value)
        
        if row and column:
            self.worksheet.cell(row=row, column=column).fill = PatternFill(
                start_color=color, end_color=color, fill_type="solid"
            )
            
    def colorizer_based_on_cell_value(self, row: int, column: int, color: str):
        """Fill a single cell ``(row, column)`` with a solid background color.

        Applies ``PatternFill(start_color=color, end_color=color, fill_type="solid")``
        when both ``row`` and ``column`` are truthy (non-zero, non-``None``). Does not
        check whether the cell exists in the populated range and does not save.

        Args:
            row (int): 1-based row index.
            column (int): 1-based column index.
            color (str): RGB hex fill string (e.g. ``"FF0000"`` or ``"FFFF0000"``).

        Returns:
            None
        """
        if row and column:
            self.worksheet.cell(row=row, column=column).fill = PatternFill(
                start_color=color, end_color=color, fill_type="solid"
            )
    
    def special_styler(self, color_dict: Dict[AnyStr, List[AnyStr]], not_to_save: bool=False):
        """Apply per-column header fill colors plus body styling, autosize and optionally save.

        For each ``(color, columns_letters)`` in ``color_dict``, converts column letters
        (e.g. ``"B"``) via ``column_index_from_string`` and sets those header cells to a
        solid fill of ``color``, bold 14pt ``Ericsson Hilda`` font in BLACK (``000000``),
        medium black border and shared alignment. Header columns NOT listed in
        ``color_dict`` are left completely untouched (no blue header reset).

        All data cells from ``header_row + 1`` to ``self.rows`` and ``header_column`` to
        ``self.columns`` receive the shared alignment, medium black border and normal
        11pt font. Runs ``column_width_adjuster()`` and saves unless ``not_to_save=True``.

        Args:
            color_dict (Dict[AnyStr, List[AnyStr]]): Mapping of fill hex color to list of
                Excel column letters for the header row.
            not_to_save (bool): When True, leave workbook open in memory without saving.

        Returns:
            None

        Raises:
            ValueError: Propagated from ``column_index_from_string`` for invalid letters.
        """
        header_font = Font(
            name="Ericsson Hilda", bold=True, size=14, color="000000"
        )
        for color, list_of_columns in color_dict.items():
            pattern_fill = PatternFill(
                    start_color=color, end_color=color, fill_type="solid"
                )
            for column in list_of_columns:
                column_index = column_index_from_string(column)
                self.worksheet.cell(row=self.header_row, column=column_index).fill = pattern_fill
                self.worksheet.cell(row=self.header_row, column=column_index).font = header_font
                self.worksheet.cell(row=self.header_row, column=column_index).border = self.border
                self.worksheet.cell(row=self.header_row, column=column_index).alignment = self.alignment
            
            
        i = self.header_row + 1
        while i <= self.rows:
            j = self.header_column
            while j <= self.columns:
                self.worksheet.cell(row=i, column=j).alignment = self.alignment
                self.worksheet.cell(row=i, column=j).border = self.border
                self.worksheet.cell(row=i, column=j).font = self.normal_font
                j += 1
            i += 1

        self.column_width_adjuster()
        
        if not not_to_save:
            self.save()
        

    def merger(self, range: List = None):
        """Placeholder stub for merging worksheet cells (currently a no-op).

        Body is only ``pass``; it does not call ``merge_cells`` or modify the workbook.

        Args:
            range (List | None): Unused placeholder argument.

        Returns:
            None
        """
        pass

    def save(self):
        """Persist the in-memory workbook to ``workbook_to_be_saved`` and close it.

        When ``self.workbook`` is truthy, calls ``self.workbook.save(self.workbook_to_be_saved)``,
        ``self.workbook.close()`` and ``del self.workbook``. ``del self.workbook`` removes
        the INSTANCE attribute (``self.workbook = None`` in ``__init__`` is not a class
        attribute), so a SECOND ``save()`` call raises ``AttributeError`` on
        ``if self.workbook:``. Does not clear ``self.worksheet``.

        Returns:
            None

        Raises:
            AttributeError: On a second ``save()`` call after a completed save deleted
                ``self.workbook`` (or on an uninitialized instance lacking it).
            PermissionError: If target path is locked by Excel or another process, or
                directory permissions deny writing. openpyxl ``OSError``s propagate.
        """
        if self.workbook:
            self.workbook.save(self.workbook_to_be_saved)
            self.workbook.close()
            del self.workbook
        
    @property
    def total_columns(self):
        """Tracked column count (``self.columns``).

        Maintained by ``__init__``, ``new_column_maker``, ``new_row_maker`` and
        ``blank_column_name_delete``; may differ from ``worksheet.max_column`` when callers
        write explicit indices beyond it or overwrite existing headers.

        Returns:
            int | None: Current ``self.columns`` value.
        """
        return self.columns
    
    @property
    def total_rows(self):
        """Tracked row count (``self.rows``).

        Incremented by ``new_row_maker`` overloads and row-appending ``value_adder`` calls
        (``row=None``), but not by ``value_adder`` on an explicit ``row`` number.

        Returns:
            int | None: Current ``self.rows`` value.
        """
        return self.rows
    
