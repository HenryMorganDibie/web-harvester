"""Read the client's workbook and write results back into it.

The workbook is edited in place (a copy), so the client's formatting, extra
columns and sheet order survive. Only *empty* target cells are filled: values
already present in the file are never overwritten.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .schema import DEFAULT_HEADERS, FIELDS, Record

NAME_HINTS = re.compile(r"company|organi[sz]ation|business|firm|entity|^name$|account", re.I)
CONTEXT_HINTS = re.compile(r"country|website|url|domain|city|state|address|industry|sector|location|region|description|hq", re.I)

# Order matters: parent_* patterns are tried first so "Parent Ticker" is not
# mistaken for the company's own ticker column.
_TARGET_PATTERNS = (
    ("parent_ticker", r"parent.*(ticker|symbol)"),
    ("parent_exchange", r"parent.*(exchange|bourse|market)"),
    ("parent_type", r"parent.*(public|private|government|type|status|ownership)"),
    ("parent_name", r"parent|owner|holding company"),
    ("former_name", r"former|formerly|previous|prior|old name|aka|f/k/a"),
    ("ticker", r"ticker|symbol"),
    ("exchange", r"exchange|bourse"),
    ("company_type", r"public|private|government|ownership|company type|status"),
)


@dataclass
class Company:
    row: int                      # 1-based worksheet row
    name: str
    context: dict[str, str] = field(default_factory=dict)


@dataclass
class Sheet:
    path: Path
    title: str
    header_row: int
    name_col: int
    context_cols: dict[str, int]
    target_cols: dict[str, int]   # field -> column index for columns that already exist
    companies: list[Company]


def _cell_text(value) -> str:
    return "" if value is None else str(value).strip()


def detect_header_row(ws, scan_rows: int = 10) -> int:
    best, best_hits = 1, -1
    for r in range(1, min(ws.max_row, scan_rows) + 1):
        cells = [_cell_text(c.value) for c in ws[r]]
        hits = sum(1 for c in cells if c and NAME_HINTS.search(c))
        if hits > best_hits and sum(1 for c in cells if c) >= 2:
            best, best_hits = r, hits
    return best


def read_input(path: str | Path, sheet: str | None = None, name_column: str | None = None) -> Sheet:
    path = Path(path)
    wb = load_workbook(path)  # not read_only: we need a faithful structure
    ws = wb[sheet] if sheet else wb.worksheets[0]
    header_row = detect_header_row(ws)
    headers = {c.column: _cell_text(c.value) for c in ws[header_row] if _cell_text(c.value)}

    name_col = None
    if name_column:
        for col, h in headers.items():
            if h.lower() == name_column.lower():
                name_col = col
        if name_col is None:
            raise SystemExit(f"column {name_column!r} not found; headers: {list(headers.values())}")
    else:
        # Prefer an exact "Company/Company Name" header over a loose match.
        ranked = sorted(headers.items(), key=lambda kv: (
            0 if re.fullmatch(r"(company|organi[sz]ation|business)( name)?|name", kv[1], re.I) else
            1 if NAME_HINTS.search(kv[1]) else 2, kv[0]))
        name_col = ranked[0][0]

    target_cols: dict[str, int] = {}
    for col, h in headers.items():
        if col == name_col:
            continue
        for fld, pattern in _TARGET_PATTERNS:
            if fld not in target_cols and re.search(pattern, h, re.I):
                target_cols[fld] = col
                break
    context_cols = {h: c for c, h in headers.items()
                    if c != name_col and c not in target_cols.values() and CONTEXT_HINTS.search(h)}

    companies: list[Company] = []
    for r in range(header_row + 1, ws.max_row + 1):
        name = _cell_text(ws.cell(r, name_col).value)
        if not name:
            continue
        ctx = {h: _cell_text(ws.cell(r, c).value) for h, c in context_cols.items()}
        companies.append(Company(row=r, name=name, context={k: v for k, v in ctx.items() if v}))
    return Sheet(path, ws.title, header_row, name_col, context_cols, target_cols, companies)


def write_output(sheet: Sheet, results: dict[int, Record], out_path: str | Path, review_threshold: float = 0.6) -> dict:
    """Write results into a copy of the input workbook and add QA sheets."""
    wb = load_workbook(sheet.path)
    ws = wb[sheet.title]
    cols = dict(sheet.target_cols)
    next_col = ws.max_column + 1
    bold = Font(bold=True)
    for fld in FIELDS:
        if fld not in cols:
            cols[fld] = next_col
            cell = ws.cell(sheet.header_row, next_col, DEFAULT_HEADERS[fld])
            cell.font = bold
            ws.column_dimensions[get_column_letter(next_col)].width = max(18, len(DEFAULT_HEADERS[fld]) + 2)
            next_col += 1

    filled = {f: 0 for f in FIELDS}
    for company in sheet.companies:
        rec = results.get(company.row)
        if rec is None:
            continue
        for fld in FIELDS:
            value = getattr(rec, fld)
            cell = ws.cell(company.row, cols[fld])
            if value and (cell.value is None or str(cell.value).strip() == ""):
                cell.value = value
                filled[fld] += 1
    ws.freeze_panes = ws.cell(sheet.header_row + 1, 1)

    # QA sheet: confidence, flags and sources stay out of the deliverable sheet.
    notes = wb.create_sheet("Research Notes")
    notes.append(["Row", "Company", "Confidence", "Needs review", "Flags", "Sources", "Notes"])
    for c in notes[1]:
        c.font = bold
    review_fill = PatternFill("solid", fgColor="FFF2CC")
    flagged = 0
    for company in sheet.companies:
        rec = results.get(company.row)
        if rec is None:
            notes.append([company.row, company.name, "", "NOT RESEARCHED", "", "", ""])
            continue
        needs = rec.confidence < review_threshold or any(
            f in rec.flags for f in ("llm_failed", "no_evidence")) or any("conflict" in f or "mismatch" in f for f in rec.flags)
        flagged += needs
        notes.append([company.row, company.name, round(rec.confidence, 2), "YES" if needs else "",
                      ", ".join(rec.flags), "\n".join(rec.sources), rec.notes])
        if needs:
            for c in notes[notes.max_row]:
                c.fill = review_fill
    for letter, width in zip("ABCDEFG", (6, 38, 11, 13, 46, 70, 60)):
        notes.column_dimensions[letter].width = width
    for row in notes.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    notes.freeze_panes = "A2"

    summary = wb.create_sheet("Summary")
    total = len(sheet.companies)
    researched = sum(1 for c in sheet.companies if c.row in results)
    summary.append(["Metric", "Value"])
    for c in summary[1]:
        c.font = bold
    summary.append(["Companies in file", total])
    summary.append(["Companies researched", researched])
    summary.append(["Flagged for manual review", flagged])
    for fld in FIELDS:
        summary.append([f"Filled: {DEFAULT_HEADERS[fld]}", filled[fld]])
    summary.column_dimensions["A"].width = 42
    summary.column_dimensions["B"].width = 12

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return {"total": total, "researched": researched, "flagged": flagged, "filled": filled}
