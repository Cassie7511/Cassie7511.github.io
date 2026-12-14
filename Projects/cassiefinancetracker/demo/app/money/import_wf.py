"""Wells Fargo's CSV format: bytes → parsed rows. The app imports no CSVs (Plaid only, since
2026-12-03); the parser reads the demo's statements for its stand-in for Plaid (`parse_wf_csv`) and
the synthetic ones the tests load (tests/seed.py's `import_file`). `parse_amount` reads the balance
form's amounts, and `normalize_description` is how the category rules compare descriptions."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d")
HEADERLESS_COLUMNS = (0, 1, 4)  # date, amount, description in WF's "Comma Delimited" download
_AMOUNT = re.compile(r"^[+-]?(\d+(\.\d{1,2})?|\.\d{1,2})$")


@dataclass(frozen=True)
class ParsedRow:
    line: int
    date: date
    amount_cents: int
    raw_description: str


class WFFormatError(ValueError):
    """The file isn't in a Wells Fargo CSV format we can read. The message names the line."""


def parse_amount(s: str) -> int:
    """'-45.67' → -4567. Accepts $, thousands commas and (parentheses) for negatives."""
    t = s.strip().replace("$", "").replace(",", "")
    negative = t.startswith("(") and t.endswith(")")
    if negative:
        t = t[1:-1].strip()
    if not _AMOUNT.match(t):
        raise ValueError(f"not an amount: {s!r}")
    cents = int(Decimal(t) * 100)
    return -cents if negative else cents


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _parse_date(s: str) -> date | None:
    s = s.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _header_columns(cells: list[str], line: int) -> tuple[int, int, int]:
    wanted = {"Date": "date", "Amount": "amount", "Description": "description"}
    found: dict[str, int] = {}
    for label, needle in wanted.items():
        for i, cell in enumerate(cells):
            if needle in cell.strip().lower():
                found[label] = i
                break
    missing = [label for label in wanted if label not in found]
    if missing:
        raise WFFormatError(
            f"line {line}: this looks like a header row, but it has no {', '.join(missing)} column. "
            "Expected Wells Fargo's Comma Delimited download."
        )
    return found["Date"], found["Amount"], found["Description"]


def _csv_rows(reader):
    """Yield rows; a csv-module error becomes a WFFormatError that names the line."""
    while True:
        try:
            cells = next(reader)
        except StopIteration:
            return
        except csv.Error as err:
            raise WFFormatError(f"line {reader.line_num}: {err}.") from None
        yield cells


def parse_wf_csv(text: str) -> list[ParsedRow]:
    """Parse a WF CSV. Headerless 5-column files are the norm; a header row is detected and used."""
    # newline="" lets the csv module handle \r\n, \n and old Mac-style bare \r line endings.
    reader = csv.reader(io.StringIO(text.lstrip("﻿"), newline=""))
    columns: tuple[int, int, int] | None = None
    rows: list[ParsedRow] = []
    for cells in _csv_rows(reader):
        if not any(c.strip() for c in cells):
            continue
        line = reader.line_num
        if columns is None:
            if _parse_date(cells[0]) is None:
                columns = _header_columns(cells, line)
                continue
            columns = HEADERLESS_COLUMNS
        date_i, amount_i, desc_i = columns
        if len(cells) <= max(columns):
            raise WFFormatError(f"line {line}: expected at least {max(columns) + 1} columns, found {len(cells)}.")
        day = _parse_date(cells[date_i])
        if day is None:
            raise WFFormatError(f"line {line}: {cells[date_i]!r} is not a date.")
        try:
            amount = parse_amount(cells[amount_i])
        except ValueError:
            raise WFFormatError(f"line {line}: {cells[amount_i]!r} is not an amount.") from None
        rows.append(ParsedRow(line, day, amount, cells[desc_i].strip()))
    return rows


def normalize_description(s: str) -> str:
    return " ".join(s.upper().split())
