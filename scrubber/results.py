"""Result files: the user's original rows plus one status column, as CSV or XLSX."""

import csv
import io
from datetime import date, datetime

from .phone import ParsedFile, cell_text, format_number


def _rows_for(parsed: ParsedFile, numbers: list) -> list:
    """Full original rows for the given numbers (falls back to the bare number)."""
    out = []
    for num in numbers:
        row = parsed.rows.get(num)
        out.append(list(row) if row is not None else [format_number(num)])
    return out


def _build_csv(header: list, rows: list) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\r\n')
    writer.writerow(header)
    for row in rows:
        writer.writerow([cell_text(c) for c in row])
    return ('\ufeff' + buf.getvalue()).encode('utf-8')


def _xlsx_cell(value):
    """Keep native numbers/dates for Excel output; everything else as text."""
    if value is None or value == '':
        return None
    if isinstance(value, (int, float, datetime, date)) and not isinstance(value, bool):
        return value
    return cell_text(value)


def _build_xlsx(header: list, rows: list) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet('Results')
    ws.append(header)
    for row in rows:
        ws.append([_xlsx_cell(c) for c in row])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_result_file(
    parsed: ParsedFile, groups: list[tuple[list, str]], excel: bool,
    column: str = 'dnc_status',
) -> tuple[str, bytes]:
    """
    Build a result file from (numbers, status) groups: every original column
    for each number, plus a trailing ``column`` holding the status.

    Returns (extension, bytes). Excel uploads get an .xlsx back, everything
    else gets a UTF-8 (BOM) CSV.
    """
    base_header = parsed.output_header
    width = len(base_header)
    header = base_header + [column]
    rows = []
    for numbers, status in groups:
        for row in _rows_for(parsed, numbers):
            row = row[:width] + [''] * (width - len(row))   # align status column
            rows.append(row + [status])
    if excel:
        return '.xlsx', _build_xlsx(header, rows)
    return '.csv', _build_csv(header, rows)
