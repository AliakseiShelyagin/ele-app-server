"""Purchase list (invoice / pro-forma / order confirmation) PDF parser.

There is no universal form - every supplier has its own layout, and most documents are
Polish (often bilingual PL/EN). The parser therefore works by keywords:

* Header fields: a label phrase is located on the page (word coordinates), the value is
  taken either to the right of the label on the same line or from the lines directly
  below it, and must match the field's value pattern (number with digits, date, ...).
* Parties: the block under "Sprzedawca"/"Seller" and "Odbiorca"/"Nabywca"/"Bill To".
* Items: the table whose header row contains item keywords (Lp, nazwa, ilość, cena...).
  Columns that carry no component information (VAT, PKWiU, TARIC...) are ignored.
  Cells that pdfplumber merged across rows are split back by line counts.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from ...settings import settings
from ...text_utils import clean, norm_header, parse_int
from ..models import ParsedDocument, ParsedRow

log = logging.getLogger("parser.purchase")

DATE_RE = re.compile(
    r"\b(\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}[- ](?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*[- ]\d{2,4})\b",
    re.I,
)
ID_RE = re.compile(r"\b(?=[A-Z0-9/\-_.]*\d)[A-Z0-9][A-Z0-9/\-_.]{3,}\b", re.I)

# field -> (label phrases (normalized), value regex)
HEADER_FIELDS: dict[str, tuple[list[str], re.Pattern]] = {
    "invoice_number": ([
        "faktura vat nr", "faktura proforma nr", "faktura pro forma nr", "faktura nr", "nr faktury",
        "numer faktury", "invoice no", "invoice number", "proforma nr", "rachunek nr", "faktura",
    ], ID_RE),
    "order_number": ([
        "numer zamowienia", "nr zamowienia", "zamowienie nr", "purchase order no", "purchase order",
        "order no", "order number", "zamowienie zakupu klienta",
    ], ID_RE),
    "document_date": (["data wystawienia", "data faktury", "invoice date", "date of issue", "data dokumentu"], DATE_RE),
    "delivery_date": (["data dostawy", "data sprzedazy", "data wykonania uslugi", "ship date", "delivery date"], DATE_RE),
    "order_date": (["data zamowienia", "order date"], DATE_RE),
    "customer_number": (["numer klienta", "nr klienta", "customer number", "customer no"], ID_RE),
    "contact_name": (["osoba kontaktowa", "contact name"], re.compile(r"[^\d\s].{2,}")),
}

SENDER_LABELS = ["sprzedawca", "sprzedawca podatnik", "seller", "wystawca", "dostawca", "vendor", "supplier"]
RECEIVER_LABELS = ["odbiorca", "nabywca", "nabywca platnik", "bill to", "buyer", "customer", "ship to"]
COMPANY_HINT = re.compile(r"\b(sp\.? ?z ?o\.? ?o\.?|s\.? ?a\.?|gmbh|inc\.?|ltd\.?|llc|electronics|elektronik|korporacja|spółka)\b", re.I)

# Item-table header keywords -> column role. Checked in order, first hit wins per column.
COLUMN_ROLES: list[tuple[str, list[str]]] = [
    ("position", ["lp", "l p", "nr pozycji", "line no", "poz", "pozycja"]),
    ("quantity", ["ilosc", "quantity", "qty", "zamowiona ilosc", "quantity ordered"]),
    ("unit_price", ["cena jedn", "unit price", "cena jednostkowa", "cena netto", "cena", "price"]),
    ("total", ["wartosc netto", "extended price", "wartosc towaru", "wartosc", "amount", "total"]),
    ("name", ["nazwa", "towar", "opis", "description", "nr katalogowy", "part number", "produkt", "product", "symbol", "indeks", "item"]),
]
IGNORED_COLUMNS = ["bez rabatu", "pkwiu","vat", "podatku", "st %", "brutto", "rabat", "narzut", "jedn m", "wyslana", "shipped",
                   "oczekujaca", "pending", "taric", "gtu"]
IGNORED_LINE_PREFIXES = ("taric", "coo", "aco", "cod", "eccn", "hts", "pkwiu", "rohs", "kraj pochodzenia", "country of origin", "cn code")
MPN_LINE = re.compile(r"(?:numer katalogowy u producenta|nr katalogowy producenta|manufacturer part (?:no|number)|mfr\.? ?(?:part )?(?:no|#|number)|mpn)\s*[:.]?\s*(\S+)", re.I)
DISTRIBUTOR_HINT = ("mouser", "tme", "digi", "farnell", "katalogowy", "indeks", "symbol", "lcsc", "rs ")


@dataclass
class Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float


@dataclass
class Line:
    words: list[Word]

    @property
    def top(self) -> float:
        return min(w.top for w in self.words)

    @property
    def bottom(self) -> float:
        return max(w.bottom for w in self.words)

    def text(self, x_from: float = -1e9, x_to: float = 1e9) -> str:
        return " ".join(w.text for w in self.words if w.x1 >= x_from and w.x0 <= x_to)


def _lines(words: list[Word]) -> list[Line]:
    lines: list[Line] = []
    for w in sorted(words, key=lambda w: (round(w.top), w.x0)):
        if lines and abs(lines[-1].words[0].top - w.top) <= 2.5:
            lines[-1].words.append(w)
        else:
            lines.append(Line([w]))
    for ln in lines:
        ln.words.sort(key=lambda w: w.x0)
    return lines


def _find_label(lines: list[Line], label: str) -> list[tuple[int, int, int]]:
    """Return (line index, first word index, last word index) of every label occurrence."""
    target = label.split()
    hits = []
    for li, ln in enumerate(lines):
        normed = [norm_header(w.text) for w in ln.words]
        for i in range(len(normed)):
            # a label word may be glued with punctuation ("Sprzedawca/podatnik") -> compare token streams
            stream: list[str] = []
            j = i
            while j < len(normed) and len(stream) < len(target):
                stream.extend(normed[j].split())
                j += 1
            if stream[: len(target)] == target:
                hits.append((li, i, j - 1))
    return hits


def _value_near(lines: list[Line], hit: tuple[int, int, int], pattern: re.Pattern) -> str:
    li, wi, wj = hit
    ln = lines[li]
    label_x0, label_x1 = ln.words[wi].x0, ln.words[wj].x1
    # 1) right of the label, same line, until a large horizontal gap
    right: list[str] = []
    prev_x1 = label_x1
    for w in ln.words[wj + 1:]:
        if w.x0 - prev_x1 > 60:
            break
        right.append(w.text)
        prev_x1 = w.x1
    m = pattern.search(" ".join(right).lstrip(":").strip())
    if m:
        return m.group(0).strip()
    # 2) below the label, overlapping its x range
    height = max(ln.bottom - ln.top, 6)
    for below in lines[li + 1: li + 5]:
        if below.top - ln.bottom > height * 4.5:
            break
        text = below.text(label_x0 - 15, label_x1 + 15)
        m = pattern.search(text)
        if m:
            return m.group(0).strip()
    return ""


def _party_block(lines: list[Line], labels: list[str], stop_x: float | None = None) -> str:
    for label in sorted(labels, key=len, reverse=True):
        for li, wi, _ in _find_label(lines, label):
            x0 = lines[li].words[wi].x0 - 5
            # the block ends where the next label of the same line starts (two-column headers)
            x1 = 1e9
            for w in lines[li].words[wi + 1:]:
                if w.x0 > x0 + 40 and norm_header(w.text) in (RECEIVER_LABELS + SENDER_LABELS):
                    x1 = w.x0 - 5
                    break
            collected: list[str] = []
            for below in lines[li + 1: li + 4]:
                text = below.text(x0, x1).strip()
                if not text:
                    continue
                if re.search(r"\d{2}-\d{3}|\bnip\b|\bul\.|\d{3,}", text, re.I) and collected:
                    break
                if collected and not text.isupper():
                    break
                collected.append(text)
                if not text.isupper():
                    break
            name = " ".join(collected).strip()
            if name and not re.fullmatch(r"[X\s]+", name):
                return name
    return ""


def _known_supplier(full_text: str) -> str:
    low = full_text.lower()
    for name in settings.get("purchase_parser.known_suppliers", []):
        if name.lower() in low:
            return name
    return ""


# ---- items ------------------------------------------------------------------------
def _column_roles(header: list[str | None]) -> dict[int, str]:
    roles: dict[int, str] = {}
    used: set[str] = set()
    for idx, cell in enumerate(header):
        h = norm_header(cell or "")
        if not h or any(k in h for k in IGNORED_COLUMNS) and "wartosc netto" not in h:
            continue
        for role, keys in COLUMN_ROLES:
            if role in used:
                continue
            if any(h == k or h.startswith(k + " ") or (len(k) > 3 and k in h) for k in keys):
                roles[idx] = role
                used.add(role)
                break
    return roles


def _split_name_cell(lines: list[str], header_lines: list[str], row: ParsedRow) -> None:
    """Distribute the text lines of one item's name cell onto row fields."""
    free: list[str] = []
    for i, line in enumerate(lines):
        line = clean(line)
        if not line:
            continue
        low = norm_header(line)
        if low.startswith(IGNORED_LINE_PREFIXES):
            continue
        m = MPN_LINE.search(line)
        if m:
            row.manufacturer_part = m.group(1)
            continue
        hint = norm_header(header_lines[i]) if i < len(header_lines) and len(header_lines) == len(lines) else ""
        if hint and any(k in hint for k in ("indeks", "symbol", "katalogowy")) and " " not in line:
            if "producenta" in hint:
                row.manufacturer_part = line
            else:
                row.supplier_part = line
            continue
        free.append(line)
    for line in free:
        looks_like_pn = " " not in line and re.search(r"\d", line) and len(line) >= 3
        if looks_like_pn and not row.part_number:
            row.part_number = line
        elif looks_like_pn and not row.supplier_part:
            row.supplier_part = line
        else:
            row.description = f"{row.description} {line}".strip()
    first_hdr = norm_header(header_lines[0]) if header_lines else ""
    # "Nr katalogowy Mouser" first: the first part number is the distributor's, not the MPN.
    if row.part_number and row.manufacturer_part and any(k in first_hdr for k in DISTRIBUTOR_HINT):
        if not row.supplier_part:
            row.supplier_part = row.part_number
        row.part_number = row.manufacturer_part


def _explode_rows(table_rows: list[list[str | None]], roles: dict[int, str]) -> list[list[list[str]]]:
    """Return items as lists of cell line-lists, splitting cells merged by pdfplumber."""
    items: list[list[list[str]]] = []
    count_col = next((i for i, r in roles.items() if r == "position"), None)
    if count_col is None:
        count_col = next((i for i, r in roles.items() if r == "quantity"), None)
    for raw in table_rows:
        cells = [(c or "").split("\n") for c in raw]
        if not any(any(x.strip() for x in c) for c in cells):
            continue
        n = 1
        if count_col is not None and count_col < len(cells):
            n = max(1, len([x for x in cells[count_col] if x.strip()]))
        for k in range(n):
            item = []
            for c in cells:
                c = [x for x in c if x.strip()]
                if n > 1 and len(c) % n == 0 and len(c) >= n:
                    per = len(c) // n
                    item.append(c[k * per:(k + 1) * per])
                elif n == 1:
                    item.append(c)
                else:
                    item.append([])
            items.append(item)
    return items


def _rows_from_tables(tables: list[list[list[str | None]]], supplier: str) -> list[ParsedRow]:
    rows: list[ParsedRow] = []
    for table in tables:
        for hi, header in enumerate(table[:6]):
            roles = _column_roles(header)
            if "name" not in roles.values() or not ({"quantity", "unit_price", "total"} & set(roles.values())):
                continue
            name_col = next(i for i, r in roles.items() if r == "name")
            header_lines = [x for x in (header[name_col] or "").split("\n") if x.strip()]
            for item in _explode_rows(table[hi + 1:], roles):
                row = ParsedRow(supplier=supplier)
                for col, role in roles.items():
                    if col >= len(item):
                        continue
                    lines = item[col]
                    text = clean(" ".join(lines))
                    if role == "name":
                        _split_name_cell(lines, header_lines, row)
                    elif role == "quantity":
                        row.quantity = parse_int(text)
                    elif role == "unit_price":
                        row.price = text
                    elif role == "total" and text:
                        row.extra["Total"] = text
                if (row.part_number or row.manufacturer_part or row.supplier_part) and row.quantity is not None:
                    rows.append(row)
            break
    return rows


ITEM_LINE = re.compile(r"^\s*(\d{1,3})\s+(\S+)\s+(\d+)\s+([\d\s]+[.,]\d{2,4})\s+([\d\s]+[.,]\d{2})\s*$")


def _rows_from_text(lines: list[str], supplier: str) -> list[ParsedRow]:
    """Fallback for layouts without ruled tables: 'Lp PART QTY PRICE TOTAL' + labelled lines."""
    rows: list[ParsedRow] = []
    current: ParsedRow | None = None
    for line in lines:
        m = ITEM_LINE.match(line)
        if m:
            current = ParsedRow(supplier=supplier, part_number=m.group(2), quantity=int(m.group(3)), price=m.group(4).strip())
            current.extra["Total"] = m.group(5).strip()
            rows.append(current)
            continue
        if current is None:
            continue
        mpn = MPN_LINE.search(line)
        if mpn:
            current.supplier_part = current.supplier_part or current.part_number
            current.part_number = current.manufacturer_part = mpn.group(1)
        elif not norm_header(line).startswith(IGNORED_LINE_PREFIXES) and not current.description:
            current.description = clean(line)
    return rows


def parse_purchase(path: Path) -> ParsedDocument:
    import pdfplumber

    all_lines: list[Line] = []
    text_lines: list[str] = []
    tables: list = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            words = [Word(w["text"], w["x0"], w["x1"], w["top"], w["bottom"]) for w in page.extract_words(keep_blank_chars=False, use_text_flow=False)]
            all_lines.extend(_lines(words))
            text_lines.extend((page.extract_text() or "").splitlines())
            tables.extend(page.extract_tables())
    if not all_lines:
        raise ValueError("PDF has no text layer (scanned image?) - OCR is not supported yet")
    full_text = "\n".join(text_lines)

    meta: dict[str, str] = {}
    for field, (labels, pattern) in HEADER_FIELDS.items():
        for label in sorted(labels, key=len, reverse=True):
            value = ""
            for hit in _find_label(all_lines, label):
                value = _value_near(all_lines, hit, pattern)
                if value:
                    break
            if value:
                meta[field] = value
                break
    sender = _party_block(all_lines, SENDER_LABELS) or _known_supplier(full_text)
    if not sender and COMPANY_HINT.search(text_lines[0] if text_lines else ""):
        sender = clean(text_lines[0])
    meta["sender"] = sender
    meta["receiver"] = _party_block(all_lines, RECEIVER_LABELS)
    meta["currency"] = "PLN" if re.search(r"\bzł\b|\bPLN\b", full_text) else ("EUR" if "EUR" in full_text else
                       ("USD" if "USD" in full_text else settings.get("purchase_parser.default_currency", "")))
    meta = {k: v for k, v in meta.items() if v}

    rows = _rows_from_tables(tables, sender)
    warnings = []
    if not rows:
        rows = _rows_from_text(text_lines, sender)
    if not rows:
        warnings.append("no item table found")
    ident = meta.get("invoice_number") or meta.get("order_number")
    log.info("parsed purchase %s: %d rows, id=%s, sender=%s", path.name, len(rows), ident, sender)
    return ParsedDocument(rows=rows, meta=meta, warnings=warnings,
                          suggested_tags={"purchase": [ident]} if ident else {})
