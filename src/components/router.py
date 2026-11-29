"""Component index API: list/viewer, usage across documents, search, reindex."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .. import db, jobs
from ..tags import ensure_tags
from ..auth import Session, require_session
from ..settings import settings
from . import live
from . import parametric
from . import search as search_mod
from .indexer import add_manual, icon_for

router = APIRouter(prefix="/api/components", tags=["components"])


def card(r: sqlite3.Row) -> dict:
    types = db.loads(r["part_types"], [])
    return {
        "id": r["id"], "part_number": r["part_number"], "manufacturer": r["manufacturer"],
        "part_types": types, "summary": r["summary"], "status": r["status"],
        "has_image": bool(r["image_file"]),
        "icon": r["icon"] or icon_for(types),
    }


def cards(con: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    return {r["id"]: card(r) for r in con.execute(f"SELECT * FROM components WHERE id IN ({q})", ids)}


def usage(con: sqlite3.Connection, component_id: int) -> dict:
    projects: dict[int, dict] = {}
    pcbs: dict[int, dict] = {}
    purchases: list[dict] = []
    docs = con.execute(
        "SELECT DISTINCT d.id, d.doc_type, d.name, d.version, d.meta, d.uploaded_at, d.family_id FROM document_rows r "
        "JOIN documents d ON d.id = r.document_id WHERE r.component_id=? ORDER BY d.uploaded_at DESC", (component_id,)).fetchall()
    for d in docs:
        tags = con.execute("SELECT t.id, t.kind, t.name FROM document_tags dt JOIN tags t ON t.id=dt.tag_id "
                           "WHERE dt.document_id=?", (d["id"],)).fetchall()
        qty = con.execute("SELECT SUM(COALESCE(quantity,0)) q FROM document_rows WHERE document_id=? AND component_id=?",
                          (d["id"], component_id)).fetchone()["q"]
        if d["doc_type"] == "purchase":
            meta = db.loads(d["meta"], {})
            purchases.append({
                "document_id": d["id"], "name": d["name"], "quantity": qty,
                "identifier": meta.get("invoice_number") or meta.get("order_number") or d["name"],
                "sender": meta.get("sender", ""), "date": meta.get("document_date", ""),
            })
            continue
        for t in tags:
            if t["kind"] == "project":
                projects.setdefault(t["id"], {"id": t["id"], "name": t["name"]})
            elif t["kind"] == "pcb":
                p = pcbs.setdefault(t["id"], {"id": t["id"], "name": t["name"], "versions": []})
                p["versions"].append({"document_id": d["id"], "version": d["version"], "bom_name": d["name"],
                                      "quantity": qty, "doc_type": d["doc_type"]})
    return {"projects": list(projects.values()), "pcbs": list(pcbs.values()), "purchases": purchases}


def full(con: sqlite3.Connection, component_id: int) -> dict | None:
    r = con.execute("SELECT * FROM components WHERE id=?", (component_id,)).fetchone()
    if not r:
        return None
    out = card(r)
    out.update(
        description=r["description"], params=db.loads(r["params"], {}), datasheet_url=r["datasheet_url"],
        sources=db.loads(r["sources"], []), updated_at=r["updated_at"], error=r["error"],
        aliases=[dict(a) for a in con.execute(
            "SELECT alias, kind, supplier FROM component_aliases WHERE component_id=? ORDER BY kind, alias", (component_id,))],
        usage=usage(con, component_id),
        tags=[dict(t) for t in con.execute(
            "SELECT t.id, t.kind, t.name FROM component_tags ct JOIN tags t ON t.id = ct.tag_id "
            "WHERE ct.component_id=? ORDER BY t.kind, t.name COLLATE NOCASE", (component_id,))],
    )
    return out


@router.get("")
def list_components(q: str = "", type: str = "", offset: int = 0, limit: int = 50,
                    _: Session = Depends(require_session)) -> dict:
    limit = max(1, min(limit, 200))
    sql, args = "SELECT * FROM components c WHERE 1=1", []
    if q:
        sql += (" AND (c.part_number LIKE ? OR c.summary LIKE ? OR c.manufacturer LIKE ? OR EXISTS "
                "(SELECT 1 FROM component_aliases a WHERE a.component_id=c.id AND a.alias LIKE ?) OR EXISTS "
                "(SELECT 1 FROM component_tags ct JOIN tags t ON t.id=ct.tag_id WHERE ct.component_id=c.id "
                "AND t.name LIKE ?))")
        args += [f"%{q}%"] * 5
    if type:
        sql += " AND c.part_types LIKE ?"
        args.append(f'%"{type}"%')
    with db.connection() as con:
        total = con.execute(sql.replace("SELECT *", "SELECT COUNT(*)", 1), args).fetchone()[0]
        rows = con.execute(sql + " ORDER BY c.part_number COLLATE NOCASE LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
    return {"total": total, "items": [card(r) for r in rows]}


class ManualIn(BaseModel):
    part_number: str
    manufacturer: str = ""
    description: str = ""
    footprint: str = ""
    aliases: list[str] = []


@router.post("")
def add_component(body: ManualIn, _: Session = Depends(require_session)) -> dict:
    """Manual addition to the index; the indexer then fills in what it can."""
    try:
        cid, created = add_manual(body.part_number, body.manufacturer, body.description, body.footprint, body.aliases)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"id": cid, "created": created}


class ParametricIn(BaseModel):
    type: str = ""
    selected: dict[str, list[str]] = {}
    text: dict[str, str] = {}
    items: bool = False


@router.post("/parametric")
def parametric_search(body: ParametricIn, _: Session = Depends(require_session)) -> dict:
    """Facets of one component type; with items=true also the matching component cards."""
    limit = settings.get("components.parametric_result_limit", 200)
    return parametric.search(body.type, body.selected, body.text, with_items=body.items, limit=limit)


class LookupIn(BaseModel):
    queries: list[str]


@router.post("/lookup")
def lookup(body: LookupIn, _: Session = Depends(require_session)) -> dict:
    """Scanner: scanned strings that are not in the index -> part-number candidates (previews).
    Details are filled in the background; poll GET /lookup/{preview_id}."""
    return {"candidates": live.lookup(body.queries[:50])}


@router.get("/lookup/{preview_id}")
def lookup_preview(preview_id: str, _: Session = Depends(require_session)) -> dict:
    item = live.previews.get(preview_id)
    if not item:
        raise HTTPException(404, "preview expired")
    return live.public(item)


@router.post("/lookup/{preview_id}/add")
def lookup_add(preview_id: str, _: Session = Depends(require_session)) -> dict:
    try:
        cid = live.add_to_index(preview_id)
    except KeyError:
        raise HTTPException(404, "preview expired")
    return {"id": cid}


@router.get("/{component_id}")
def get_component(component_id: int, _: Session = Depends(require_session)) -> dict:
    with db.connection() as con:
        c = full(con, component_id)
    if not c:
        raise HTTPException(404, "component not found")
    return c


class ComponentTagsIn(BaseModel):
    tags: dict[str, list[str]]  # kind -> names; kinds from config components.tag_kinds


@router.put("/{component_id}/tags")
def set_tags(component_id: int, body: ComponentTagsIn, _: Session = Depends(require_session)) -> dict:
    """Replace the tags assigned to a component by hand (per kind given in the body)."""
    kinds = settings.get("components.tag_kinds", ["project", "pcb"])
    bad = [k for k in body.tags if k not in kinds]
    if bad:
        raise HTTPException(400, f"tag kinds must be among {kinds}")
    with db.transaction() as con:
        if not con.execute("SELECT 1 FROM components WHERE id=?", (component_id,)).fetchone():
            raise HTTPException(404, "component not found")
        for kind, names in body.tags.items():
            con.execute("DELETE FROM component_tags WHERE component_id=? AND tag_id IN "
                        "(SELECT id FROM tags WHERE kind=?)", (component_id, kind))
            ids = ensure_tags(con, kind, names)
            con.executemany("INSERT OR IGNORE INTO component_tags(component_id, tag_id) VALUES (?,?)",
                            [(component_id, i) for i in ids])
        c = full(con, component_id)
    return c


@router.get("/{component_id}/image")
def image(component_id: int, _: Session = Depends(require_session)) -> FileResponse:
    with db.connection() as con:
        r = con.execute("SELECT image_file FROM components WHERE id=?", (component_id,)).fetchone()
    if not r or not r["image_file"]:
        raise HTTPException(404, "no image")
    return FileResponse(settings.path("images_dir") / r["image_file"], media_type="image/png")


@router.post("/{component_id}/reindex")
def reindex(component_id: int, _: Session = Depends(require_session)) -> dict:
    with db.connection() as con:
        if not con.execute("SELECT 1 FROM components WHERE id=?", (component_id,)).fetchone():
            raise HTTPException(404, "component not found")
        con.execute("UPDATE components SET status='pending' WHERE id=?", (component_id,))
    return {"job_id": jobs.enqueue("index_component", {"component_id": component_id})}


class SearchIn(BaseModel):
    queries: list[str]
    limit: int | None = None


@router.post("/search")
def search(body: SearchIn, _: Session = Depends(require_session)) -> dict:
    res = search_mod.search(body.queries[:50], body.limit)
    with db.connection() as con:
        info = cards(con, [r["component_id"] for r in res["results"]])
        exact = full(con, res["exact"][0]) if len(res["exact"]) == 1 else None
    results = [r | {"component": info[r["component_id"]]} for r in res["results"] if r["component_id"] in info]
    return {"exact": exact, "exact_ids": res["exact"], "results": results}
