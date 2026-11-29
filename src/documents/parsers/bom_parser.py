"""BOM parser: .xls / .xlsx / .csv / .txt / .xml -> universal rows.

Every format is first turned into a plain grid (list of rows of strings). The header
row is then located by matching cells against column synonyms, and columns are mapped
onto the universal BOM fields. Unknown columns are kept in `extra`.
"""
from __future__ import annotations

import csv
import io
import logging
from collections import Counter
from pathlib import Path

from lxml import etree

from ...settings import settings
from ...text_utils import clean, norm_header, parse_int
from ..models import ParsedDocument, ParsedRow

log = logging.getLogger("parser.bom")

# Universal field -> header synonyms (normalized with norm_header). Order matters:
# the more specific fields are matched first so "Manufacturer Part Number" never
# lands in "part_number".
FIELD_SYNONYMS: dict[str, list[str]] = {
    "manufacturer_part": [
        "manufacturer part number", "manufacturer part", "mfr part number", "mfr part", "mfr part #",
        "mfr #", "mfr no", "mpn", "manufacturer pn", "mfg part number", "mfg part", "manufacturer part no",
        "nr katalogowy producenta", "numer katalogowy producenta",
    ],
    "supplier_part": [
        "supplier part number", "supplier part", "supplier pn", "supplier part no", "supplier 1 part number",
        "vendor part number", "vendor part", "distributor part number", "order code", "order number",
        "digikey part number", "digi key part number", "mouser part number", "mouser part", "lcsc",
        "lcsc part", "lcsc part number", "farnell", "tme", "sku",
    ],
    "reference_designators": [
        "designator", "designators", "reference", "references", "reference designator",
        "reference designators", "ref des", "refdes", "ref", "refs", "parts",
    ],
    "supplier": ["supplier", "supplier 1", "vendor", "distributor", "dostawca"],
    "price": ["price", "unit price", "cost", "unit cost", "cena", "supplier unit price", "supplier 1 unit price"],
    "quantity": ["quantity", "qty", "count", "amount", "ilosc", "szt", "pcs"],
    "description": ["description", "desc", "opis", "comment", "value"],
    "part_number": ["part number", "part no", "part #", "pn", "name", "part", "part name", "component"],
    "manufacturer": ["manufacturer", "mfr", "mfg", "manufacturer name", "producent", "manufacturer 1"],
}


# ---- grid readers ----------------------------------------------------------------
def _grid_xlsx(data: bytes) -> list[list[str]]:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    best: list[list[str]] = []
    for ws in wb.worksheets:  # pick the sheet that yields the most rows after header detection
        grid = [[clean(c) for c in row] for row in ws.iter_rows(values_only=True)]
        if _score_grid(grid) > _score_grid(best):
            best = grid
    return best


def _grid_xls(data: bytes) -> list[list[str]]:
    import xlrd

    book = xlrd.open_workbook(file_contents=data)
    best: list[list[str]] = []
    for sh in book.sheets():
        grid = [[clean(sh.cell_value(r, c)) for c in range(sh.ncols)] for r in range(sh.nrows)]
        if _score_grid(grid) > _score_grid(best):
            best = grid
    return best


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1250", "latin-1"):
        try:
            text = data.decode(enc)
            if enc == "utf-16" and "\x00" in text:
                continue
            return text
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _grid_delimited(data: bytes) -> list[list[str]]:
    text = _decode_text(data)
    sample = "\n".join(text.splitlines()[:50])
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        counts = Counter({d: sample.count(d) for d in (",", ";", "\t", "|")})
        delimiter = counts.most_common(1)[0][0] if counts.most_common(1)[0][1] else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return [[clean(c) for c in row] for row in reader]


def _grid_xml(data: bytes) -> list[list[str]]:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, recover=True)
    root = etree.fromstring(data, parser)
    ns_ss = "urn:schemas-microsoft-com:office:spreadsheet"
    # Excel 2003 "XML Spreadsheet": Workbook/Worksheet/Table/Row/Cell/Data
    rows = root.findall(f".//{{{ns_ss}}}Row")
    if rows:
        grid = []
        for row in rows:
            cells = []
            for cell in row.findall(f"{{{ns_ss}}}Cell"):
                idx = cell.get(f"{{{ns_ss}}}Index")
                if idx:
                    while len(cells) < int(idx) - 1:
                        cells.append("")
                d = cell.find(f"{{{ns_ss}}}Data")
                cells.append(clean(d.text if d is not None else ""))
            grid.append(cells)
        return grid
    # Generic XML table: find the element name that repeats most under one parent.
    best_parent, best_tag, best_n = None, None, 0
    for parent in root.iter():
        if not isinstance(parent.tag, str):
            continue
        counts = Counter(ch.tag for ch in parent if isinstance(ch.tag, str))
        for tag, n in counts.items():
            if n > best_n:
                best_parent, best_tag, best_n = parent, tag, n
    if best_parent is None or best_n < 1:
        return []
    records: list[dict[str, str]] = []
    for el in best_parent.findall(best_tag):
        rec = {k: clean(v) for k, v in el.attrib.items()}  # attribute style (Altium)
        for ch in el:  # element style <Row><Name>..</Name></Row>
            if isinstance(ch.tag, str):
                rec[etree.QName(ch).localname] = clean("".join(ch.itertext()))
        records.append(rec)
    columns: list[str] = []
    for rec in records:
        for k in rec:
            if k not in columns:
                columns.append(k)
    # Prefer human captions if the file declares <COLUMN Name=.. Caption=..>.
    captions = {c.get("Name"): c.get("Caption") for c in root.iter() if isinstance(c.tag, str)
                and c.tag.upper() == "COLUMN" and c.get("Name") and c.get("Caption")}
    header = [captions.get(c, c) for c in columns]
    return [header] + [[rec.get(c, "") for c in columns] for rec in records]


READERS = {
    ".xlsx": _grid_xlsx,
    ".xlsm": _grid_xlsx,
    ".xls": _grid_xls,
    ".csv": _grid_delimited,
    ".txt": _grid_delimited,
    ".tsv": _grid_delimited,
    ".xml": _grid_xml,
}


# ---- header detection / mapping -------------------------------------------------
def _match_field(header_cell: str) -> str | None:
    h = norm_header(header_cell)
    if not h:
        return None
    for field, synonyms in FIELD_SYNONYMS.items():
        if h in synonyms:
            return field
    for field, synonyms in FIELD_SYNONYMS.items():  # looser: header starts with a synonym
        for syn in synonyms:
            if len(syn) >= 4 and (h.startswith(syn + " ") or h.endswith(" " + syn)):
                return field
    return None


def _map_header(row: list[str]) -> dict[int, str]:
    mapping: dict[int, str] = {}
    used: set[str] = set()
    for idx, cell in enumerate(row):
        field = _match_field(cell)
        if field and field not in used:
            mapping[idx] = field
            used.add(field)
    return mapping


def find_header(grid: list[list[str]]) -> tuple[int, dict[int, str]]:
    scan = settings.get("documents.header_scan_rows", 40)
    need = settings.get("documents.min_header_matches", 2)
    best_idx, best_map = -1, {}
    for i, row in enumerate(grid[:scan]):
        mapping = _map_header(row)
        if len(mapping) > len(best_map):
            best_idx, best_map = i, mapping
    if len(best_map) < need:
        return -1, {}
    return best_idx, best_map


def _score_grid(grid: list[list[str]]) -> int:
    if not grid:
        return -1
    idx, mapping = find_header(grid)
    if idx < 0:
        return 0
    return len(mapping) * 1000 + sum(1 for r in grid[idx + 1:] if any(r))


def grid_to_rows(grid: list[list[str]]) -> tuple[list[ParsedRow], list[str]]:
    idx, mapping = find_header(grid)
    if idx < 0:
        raise ValueError("could not find a header row with known BOM columns")
    header = grid[idx]
    warnings: list[str] = []
    if "part_number" not in mapping.values() and "manufacturer_part" not in mapping.values():
        warnings.append("no part number column found")
    rows: list[ParsedRow] = []
    for raw in grid[idx + 1:]:
        if not any(raw):
            continue
        row = ParsedRow()
        extra: dict[str, str] = {}
        for col, value in enumerate(raw):
            if not value:
                continue
            field = mapping.get(col)
            if field == "quantity":
                row.quantity = parse_int(value)
            elif field == "manufacturer":
                extra["Manufacturer"] = value
            elif field:
                setattr(row, field, value)
            else:
                name = header[col] if col < len(header) and header[col] else f"Column {col + 1}"
                extra[name] = value
        row.extra = extra
        if not (row.part_number or row.manufacturer_part or row.description or row.supplier_part):
            continue  # totals / blank separator lines
        rows.append(row)
    return rows, warnings


def parse_bom(path: Path) -> ParsedDocument:
    ext = path.suffix.lower()
    reader = READERS.get(ext)
    if reader is None:
        raise ValueError(f"unsupported BOM format: {ext}")
    grid = reader(path.read_bytes())
    rows, warnings = grid_to_rows(grid)
    log.info("parsed BOM %s: %d rows", path.name, len(rows))
    return ParsedDocument(rows=rows, meta={}, warnings=warnings)
