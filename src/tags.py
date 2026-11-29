"""Tags: multi-choice labels for projects, PCB names, versions and purchase IDs."""
from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import db
from .auth import Session, require_session, require_superuser

log = logging.getLogger("tags")

TAG_KINDS = ("project", "pcb", "version", "purchase")


def ensure_tags(con: sqlite3.Connection, kind: str, names: list[str]) -> list[int]:
    """Get-or-create tags by name (case-insensitive) and return their ids."""
    if kind not in TAG_KINDS:
        raise ValueError(f"unknown tag kind {kind}")
    ids = []
    for name in names:
        name = " ".join(str(name).split())
        if not name:
            continue
        row = con.execute("SELECT id FROM tags WHERE kind=? AND name=? COLLATE NOCASE", (kind, name)).fetchone()
        if row:
            ids.append(row["id"])
        else:
            cur = con.execute("INSERT INTO tags(kind, name, created_at) VALUES (?,?,?)", (kind, name, db.now()))
            ids.append(cur.lastrowid)
    return ids


def tags_for_documents(con: sqlite3.Connection, doc_ids: list[int]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {i: [] for i in doc_ids}
    if not doc_ids:
        return out
    q = ",".join("?" * len(doc_ids))
    for r in con.execute(
        f"SELECT dt.document_id, t.id, t.kind, t.name FROM document_tags dt JOIN tags t ON t.id = dt.tag_id "
        f"WHERE dt.document_id IN ({q}) ORDER BY t.kind, t.name COLLATE NOCASE", doc_ids,
    ):
        out[r["document_id"]].append({"id": r["id"], "kind": r["kind"], "name": r["name"]})
    return out


router = APIRouter(prefix="/api/tags", tags=["tags"])


class TagIn(BaseModel):
    kind: str
    name: str


class TagRename(BaseModel):
    name: str


@router.get("")
def list_tags(kind: str | None = None, q: str = "", _: Session = Depends(require_session)) -> list[dict]:
    sql = ("SELECT t.id, t.kind, t.name, COUNT(dt.document_id) + "
           "(SELECT COUNT(*) FROM component_tags ct WHERE ct.tag_id = t.id) AS usage FROM tags t "
           "LEFT JOIN document_tags dt ON dt.tag_id = t.id WHERE 1=1")
    args: list = []
    if kind:
        sql += " AND t.kind = ?"
        args.append(kind)
    if q:
        sql += " AND t.name LIKE ?"
        args.append(f"%{q}%")
    sql += " GROUP BY t.id ORDER BY t.name COLLATE NOCASE"
    with db.connection() as con:
        return [dict(r) for r in con.execute(sql, args)]


@router.post("")
def create_tag(body: TagIn, _: Session = Depends(require_session)) -> dict:
    if body.kind not in TAG_KINDS:
        raise HTTPException(400, f"kind must be one of {TAG_KINDS}")
    if not body.name.strip():
        raise HTTPException(400, "empty tag name")
    with db.transaction() as con:
        tag_id = ensure_tags(con, body.kind, [body.name])[0]
        row = con.execute("SELECT id, kind, name FROM tags WHERE id=?", (tag_id,)).fetchone()
    return dict(row)


@router.patch("/{tag_id}")
def rename_tag(tag_id: int, body: TagRename, _: Session = Depends(require_session)) -> dict:
    name = " ".join(body.name.split())
    if not name:
        raise HTTPException(400, "empty tag name")
    with db.transaction() as con:
        row = con.execute("SELECT kind FROM tags WHERE id=?", (tag_id,)).fetchone()
        if not row:
            raise HTTPException(404, "tag not found")
        clash = con.execute("SELECT id FROM tags WHERE kind=? AND name=? COLLATE NOCASE AND id<>?",
                            (row["kind"], name, tag_id)).fetchone()
        if clash:
            raise HTTPException(409, "a tag with this name already exists")
        con.execute("UPDATE tags SET name=? WHERE id=?", (name, tag_id))
    return {"id": tag_id, "kind": row["kind"], "name": name}


@router.delete("/{tag_id}")
def delete_tag(tag_id: int, su: Session = Depends(require_superuser)) -> dict:
    with db.transaction() as con:
        cur = con.execute("DELETE FROM tags WHERE id=?", (tag_id,))
    if not cur.rowcount:
        raise HTTPException(404, "tag not found")
    log.info("super user %s deleted tag %s", su.client_id, tag_id)
    return {"ok": True}
