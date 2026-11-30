"""Generic storage / query logic shared by every document type."""
from __future__ import annotations

import datetime as dt
import logging
import re
import secrets
import sqlite3
from collections import Counter
from pathlib import Path

from .. import db, jobs
from ..settings import settings
from ..tags import ensure_tags, tags_for_documents
from .models import ROW_FIELDS, ParsedDocument
from .types import REGISTRY, DocumentType

log = logging.getLogger("documents")

SORTS = {
    "date": "d.uploaded_at",
    "name": "d.name COLLATE NOCASE",
    "project": "project_name COLLATE NOCASE",
    "pcb": "pcb_name COLLATE NOCASE",
}
# sorted in Python: the value is a date written as on the document (see parse_date)
META_DATE_SORTS = {"document_date": "document_date"}

# month names as written on invoices: English and Polish (the first three letters; "paz" also without the accent)
_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                           "nov", "dec"))}
_MONTHS.update({m: i + 1 for i, m in enumerate(("sty", "lut", "mar", "kwi", "maj", "cze", "lip", "sie", "wrz", "paź",
                                                "lis", "gru"))}, paz=10)
_W = r"[^\W\d_]"  # a letter (any alphabet)
_DATE_PATTERNS = (  # (regex, meaning of the groups); tried in order, the first valid date wins
    (re.compile(r"(?<!\d)(\d{4})[./-](\d{1,2})[./-](\d{1,2})(?!\d)"), "ymd"),
    (re.compile(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4}|\d{2})(?!\d)"), "dmy"),
    (re.compile(rf"(?<!\d)(\d{{1,2}})\.?[- ]({_W}{{3}}){_W}*\.?,?[- ](\d{{4}}|\d{{2}})(?!\d)"), "dMy"),
    (re.compile(rf"(?<!{_W})({_W}{{3}}){_W}*\.? (\d{{1,2}})(?:st|nd|rd|th)?,? (\d{{4}})(?!\d)"), "Mdy"),
)


def parse_date(text: str) -> dt.date | None:
    """The first date in a text as found on invoices: 2026-11-17, 17.11.2026 / 17-11-26 / 17/11/2026,
    27-MAR-26, 27 March 2026, 17 listopada 2026, Nov 17, 2026; extra text ("r.", a time) is ignored."""
    s = (text or "").strip()
    for rx, order in _DATE_PATTERNS:
        for m in rx.finditer(s):
            parts = dict(zip(order, m.groups()))
            try:
                month = _MONTHS.get(parts["M"].lower(), 0) if "M" in parts else int(parts["m"])
                y = int(parts["y"])
                return dt.date(y + 2000 if y < 100 else y, month, int(parts["d"]))
            except ValueError:
                continue
    return None


def _norm(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


# browse filters by a plain value (DocumentType.value_filters): how to read the value of a document row
VALUE_FILTERS = {
    "creator": lambda r: r["creator"],
    "supplier": lambda r: db.loads(r["meta"], {}).get("sender", ""),
}


def get_type(type_id: str) -> DocumentType:
    if type_id not in REGISTRY:
        raise KeyError(type_id)
    return REGISTRY[type_id]


def _safe_filename(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._") or "file"
    return stem[-120:]


def store_file(doc_type: DocumentType, filename: str, data: bytes) -> Path:
    folder = settings.path("files_dir") / doc_type.type_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{int(db.now())}_{secrets.token_hex(4)}_{_safe_filename(filename)}"
    path.write_bytes(data)
    return path


def _first_tag_name(tags: list[dict], kind: str) -> str:
    return next((t["name"] for t in tags if t["kind"] == kind), "")


def _normalize_tags(doc_type: DocumentType, tags: dict[str, list[str]]) -> dict[str, list[str]]:
    """Strip names, drop empty ones and keep only the first tag of single-choice kinds."""
    out = {}
    for kind, names in tags.items():
        clean = [n.strip() for n in names if n and n.strip()]
        out[kind] = clean[:1] if kind in doc_type.single_tags else clean
    return out


def create_document(doc_type: DocumentType, *, filename: str, stored: Path, parsed: ParsedDocument,
                    name: str, version: str, description: str, creator: str,
                    tags: dict[str, list[str]]) -> int:
    tags = _normalize_tags(doc_type, tags)
    with db.transaction() as con:
        family_id = None
        if doc_type.versioned:
            family_id = _find_family(con, doc_type, name, tags.get("pcb", []))
            if not version.strip():
                version = _next_version(con, family_id)
        cur = con.execute(
            "INSERT INTO documents(doc_type, family_id, name, version, description, creator, original_filename,"
            " stored_file, uploaded_at, meta) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (doc_type.type_id, family_id, name, version or None, description, creator, filename,
             str(stored.relative_to(settings.path("files_dir"))), db.now(), db.dumps(parsed.meta)))
        doc_id = cur.lastrowid
        if family_id is None:
            con.execute("UPDATE documents SET family_id=? WHERE id=?", (doc_id, doc_id))
        _set_tags(con, doc_id, doc_type, tags, version)
        con.executemany(
            "INSERT INTO document_rows(document_id, position, part_number, manufacturer_part, reference_designators,"
            " supplier, supplier_part, price, description, quantity, extra) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(doc_id, i, r.part_number, r.manufacturer_part, r.reference_designators, r.supplier, r.supplier_part,
              r.price, r.description, r.quantity, db.dumps(r.extra)) for i, r in enumerate(parsed.rows)])
    jobs.enqueue("index_document", {"document_id": doc_id})
    log.info("stored %s #%s '%s' (%d rows)", doc_type.type_id, doc_id, name, len(parsed.rows))
    return doc_id


def _version_key(v: str) -> list:
    """Natural sort key: v1.10 > v1.9 > v1.2."""
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", v or "")]


def bump_version(v: str) -> str:
    """Increment the last number in a version string: v1.0 -> v1.1, v2 -> v3, rev7b -> rev8b."""
    m = list(re.finditer(r"\d+", v))
    if not m:
        return f"{v}.1" if v else settings.get("documents.default_bom_version", "v1.0")
    last = m[-1]
    number = str(int(last.group()) + 1).zfill(len(last.group()))
    return v[: last.start()] + number + v[last.end():]


def _find_family(con: sqlite3.Connection, doc_type: DocumentType, name: str, pcbs: list[str]) -> int | None:
    """Versions belong together when they share a PCB tag; without PCB tags, the same name groups them."""
    if pcbs:
        q = ",".join("?" * len(pcbs))
        row = con.execute(
            f"SELECT d.family_id FROM documents d JOIN document_tags dt ON dt.document_id=d.id JOIN tags t ON t.id=dt.tag_id "
            f"WHERE d.doc_type=? AND t.kind='pcb' AND t.name COLLATE NOCASE IN ({q}) ORDER BY d.id DESC LIMIT 1",
            [doc_type.type_id, *pcbs]).fetchone()
        if row:
            return row["family_id"]
    row = con.execute("SELECT family_id FROM documents WHERE doc_type=? AND name=? COLLATE NOCASE ORDER BY id LIMIT 1",
                      (doc_type.type_id, name)).fetchone()
    return row["family_id"] if row else None


def _next_version(con: sqlite3.Connection, family_id: int | None) -> str:
    default = settings.get("documents.default_bom_version", "v1.0")
    if family_id is None:
        return default
    existing = [r["version"] or "" for r in con.execute("SELECT version FROM documents WHERE family_id=?", (family_id,))]
    existing = [v for v in existing if v]
    if not existing:
        return default
    nxt = bump_version(max(existing, key=_version_key))
    while nxt in existing:
        nxt = bump_version(nxt)
    return nxt


def _set_tags(con: sqlite3.Connection, doc_id: int, doc_type: DocumentType,
              tags: dict[str, list[str]], version: str | None) -> None:
    con.execute("DELETE FROM document_tags WHERE document_id=?", (doc_id,))
    ids: list[int] = []
    for kind, names in _normalize_tags(doc_type, tags).items():
        if kind in doc_type.tag_kinds:
            ids += ensure_tags(con, kind, names)
    if doc_type.versioned and version:
        ids += ensure_tags(con, "version", [version])
    con.executemany("INSERT OR IGNORE INTO document_tags(document_id, tag_id) VALUES (?,?)", [(doc_id, i) for i in ids])


def _doc_summary(r: sqlite3.Row, tags: list[dict]) -> dict:
    meta = db.loads(r["meta"], {})
    return {
        "id": r["id"], "doc_type": r["doc_type"], "family_id": r["family_id"], "name": r["name"],
        "version": r["version"], "description": r["description"], "creator": r["creator"],
        "original_filename": r["original_filename"], "uploaded_at": r["uploaded_at"],
        "meta": meta, "tags": tags,
        # the *_date meta fields as read for sorting, YYYY-MM-DD (only the readable ones): the app shows
        # these, so dates written in different ways on the documents line up and the sort order is visible
        "dates": {k: d.isoformat() for k, v in meta.items() if k.endswith("_date") and (d := parse_date(str(v)))},
    }


def _value_filters(doc_type: DocumentType) -> dict:
    return {f.key: VALUE_FILTERS[f.key] for f in doc_type.value_filters if f.key in VALUE_FILTERS}


def list_documents(doc_type: DocumentType, *, q: str = "", project: list[int] | None = None,
                   pcb: list[int] | None = None, values: dict[str, list[str]] | None = None,
                   sort: str = "date", order: str = "desc") -> list[dict]:
    """Browse: one entry per family = its latest version, plus the list of all versions.
    [values]: value filter key -> accepted values (case and spacing are ignored)."""
    sql = f"""
        SELECT d.*,
          (SELECT t.name FROM document_tags dt JOIN tags t ON t.id=dt.tag_id
            WHERE dt.document_id=d.id AND t.kind='project' ORDER BY t.name LIMIT 1) AS project_name,
          (SELECT t.name FROM document_tags dt JOIN tags t ON t.id=dt.tag_id
            WHERE dt.document_id=d.id AND t.kind='pcb' ORDER BY t.name LIMIT 1) AS pcb_name
        FROM documents d
        WHERE d.doc_type=? AND d.id = (SELECT MAX(id) FROM documents x WHERE x.family_id = d.family_id)
    """
    args: list = [doc_type.type_id]
    for kind, ids in (("project", project), ("pcb", pcb)):
        if ids:
            sql += (f" AND EXISTS (SELECT 1 FROM document_tags dt WHERE dt.document_id=d.id AND dt.tag_id IN "
                    f"({','.join('?' * len(ids))}))")
            args += ids
    if q:
        like = f"%{q}%"
        sql += (" AND (d.name LIKE ? OR d.original_filename LIKE ? OR d.meta LIKE ? OR EXISTS (SELECT 1 FROM "
                "document_tags dt JOIN tags t ON t.id=dt.tag_id WHERE dt.document_id=d.id AND t.kind IN "
                "('pcb','purchase') AND t.name LIKE ?))")
        args += [like, like, like, like]
    sql += f" ORDER BY {SORTS.get(sort, SORTS['date'])} {'ASC' if order == 'asc' else 'DESC'}, d.id DESC"
    with db.connection() as con:
        rows = con.execute(sql, args).fetchall()
        readers = _value_filters(doc_type)
        for key, wanted in (values or {}).items():
            accepted = {_norm(v) for v in wanted} - {""}
            if key in readers and accepted:
                rows = [r for r in rows if _norm(readers[key](r)) in accepted]
        if sort in META_DATE_SORTS:  # documents without a readable date go last in both orders
            key = META_DATE_SORTS[sort]
            dated = [(parse_date(db.loads(r["meta"], {}).get(key, "")), r) for r in rows]
            known = sorted((x for x in dated if x[0]), key=lambda x: x[0], reverse=order != "asc")
            rows = [r for _, r in known] + [r for d, r in dated if not d]
        tags = tags_for_documents(con, [r["id"] for r in rows])
        families = [r["family_id"] for r in rows]
        versions: dict[int, list[dict]] = {f: [] for f in families}
        if families:
            for v in con.execute(
                f"SELECT id, family_id, version, uploaded_at FROM documents WHERE family_id IN "
                f"({','.join('?' * len(families))}) ORDER BY id DESC", families):
                versions[v["family_id"]].append({"id": v["id"], "version": v["version"], "uploaded_at": v["uploaded_at"]})
    out = []
    for r in rows:
        d = _doc_summary(r, tags[r["id"]])
        d["versions"] = versions.get(r["family_id"], [])
        out.append(d)
    return out


def filter_values(doc_type: DocumentType) -> dict[str, list[dict]]:
    """Every value of each value filter over the latest versions: [{value, count}] by name. Spellings
    that differ only in case or spacing count as one value, shown in the most common spelling."""
    readers = _value_filters(doc_type)
    with db.connection() as con:
        rows = con.execute("SELECT d.* FROM documents d WHERE d.doc_type=? AND d.id = "
                           "(SELECT MAX(id) FROM documents x WHERE x.family_id = d.family_id)",
                           (doc_type.type_id,)).fetchall()
    out = {}
    for key, read in readers.items():
        groups: dict[str, Counter] = {}
        for r in rows:
            raw = " ".join(str(read(r) or "").split())
            if raw:
                groups.setdefault(raw.casefold(), Counter())[raw] += 1
        out[key] = sorted(({"value": c.most_common(1)[0][0], "count": c.total()} for c in groups.values()),
                          key=lambda v: v["value"].casefold())
    return out


def get_document(doc_type: DocumentType, doc_id: int) -> dict | None:
    with db.connection() as con:
        r = con.execute("SELECT * FROM documents WHERE id=? AND doc_type=?", (doc_id, doc_type.type_id)).fetchone()
        if not r:
            return None
        d = _doc_summary(r, tags_for_documents(con, [doc_id])[doc_id])
        d["versions"] = [dict(v) for v in con.execute(
            "SELECT id, version, uploaded_at FROM documents WHERE family_id=? ORDER BY id DESC", (r["family_id"],))]
        rows = []
        for row in con.execute(
            "SELECT r.*, c.summary AS component_summary, c.status AS component_status FROM document_rows r "
            "LEFT JOIN components c ON c.id = r.component_id WHERE r.document_id=? ORDER BY r.position", (doc_id,)):
            item = {f: row[f] for f in ROW_FIELDS}
            item.update(id=row["id"], extra=db.loads(row["extra"], {}), component_id=row["component_id"],
                        component_summary=row["component_summary"] or "", component_status=row["component_status"] or "")
            rows.append(item)
        d["rows"] = rows
        d["file_path"] = r["stored_file"]
    return d


def update_document(doc_type: DocumentType, doc_id: int, *, name: str | None, description: str | None,
                    creator: str | None, tags: dict[str, list[str]] | None, meta: dict | None) -> bool:
    with db.transaction() as con:
        r = con.execute("SELECT * FROM documents WHERE id=? AND doc_type=?", (doc_id, doc_type.type_id)).fetchone()
        if not r:
            return False
        if name is not None and name.strip():
            # the name identifies the family: rename all versions together
            con.execute("UPDATE documents SET name=? WHERE family_id=?", (name.strip(), r["family_id"]))
        if description is not None:
            con.execute("UPDATE documents SET description=? WHERE id=?", (description, doc_id))
        if creator is not None and doc_type.has_creator:
            con.execute("UPDATE documents SET creator=? WHERE id=?", (creator, doc_id))
        if meta is not None:
            allowed = {m.key for m in doc_type.meta_fields}
            merged = db.loads(r["meta"], {})
            merged.update({k: str(v) for k, v in meta.items() if k in allowed})
            con.execute("UPDATE documents SET meta=? WHERE id=?", (db.dumps(merged), doc_id))
        if tags is not None:
            _set_tags(con, doc_id, doc_type, tags, r["version"])
    return True


def delete_document(doc_type: DocumentType, doc_id: int) -> bool:
    with db.transaction() as con:
        r = con.execute("SELECT * FROM documents WHERE id=? AND doc_type=?", (doc_id, doc_type.type_id)).fetchone()
        if not r:
            return False
        con.execute("DELETE FROM documents WHERE id=?", (doc_id,))
        if r["family_id"] == doc_id:  # keep the family alive under the next oldest version
            nxt = con.execute("SELECT MIN(id) m FROM documents WHERE family_id=?", (doc_id,)).fetchone()["m"]
            if nxt:
                con.execute("UPDATE documents SET family_id=? WHERE family_id=?", (nxt, doc_id))
    file_path = settings.path("files_dir") / r["stored_file"]
    try:
        file_path.unlink(missing_ok=True)
    except OSError:
        log.warning("could not delete %s", file_path)
    log.info("deleted %s #%s", doc_type.type_id, doc_id)
    return True
