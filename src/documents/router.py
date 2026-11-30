"""HTTP API for all document types: /api/docs/{type_id}/..."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..auth import Session, require_session
from ..settings import settings
from . import service
from .types import REGISTRY, DocumentType

log = logging.getLogger("documents.api")
router = APIRouter(prefix="/api/docs", tags=["documents"])


def _type(type_id: str) -> DocumentType:
    try:
        return service.get_type(type_id)
    except KeyError:
        raise HTTPException(404, f"unknown document type {type_id}")


def _parse_tags(raw: str) -> dict[str, list[str]]:
    """JSON {key: [names]}: the tags of an upload, the values of the browse filters."""
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        raise HTTPException(400, "expected JSON: {key: [names]}")
    if not isinstance(value, dict) or not all(isinstance(v, list) for v in value.values()):
        raise HTTPException(400, "expected JSON: {key: [names]}")
    return {k: [str(x) for x in v if str(x).strip()] for k, v in value.items()}


@router.get("/types")
def types(_: Session = Depends(require_session)) -> list[dict]:
    return [t.manifest() for t in REGISTRY.values()]


@router.get("/{type_id}")
def browse(type_id: str, q: str = "", project: str = "", pcb: str = "", values: str = "", sort: str = "",
           order: str = "desc", _: Session = Depends(require_session)) -> list[dict]:
    """[values]: JSON {filter key: [values]} for the type's value filters (creator, supplier...);
    without [sort] the type's default sort."""
    def ids(s: str) -> list[int]:
        return [int(x) for x in s.split(",") if x.strip().isdigit()]
    doc_type = _type(type_id)
    return service.list_documents(doc_type, q=q, project=ids(project), pcb=ids(pcb), values=_parse_tags(values),
                                  sort=sort or doc_type.default_sort, order=order)


@router.get("/{type_id}/filter-values")
def filter_values(type_id: str, _: Session = Depends(require_session)) -> dict:
    """Options of the type's value filters: {key: [{value, count}]}."""
    return service.filter_values(_type(type_id))


@router.post("/{type_id}")
async def upload(type_id: str, file: UploadFile = File(...), tags: str = Form("{}"), version: str = Form(""),
                 description: str = Form(""), creator: str = Form(""), name: str = Form(""),
                 _: Session = Depends(require_session)) -> dict:
    doc_type = _type(type_id)
    filename = file.filename or "upload"
    ext = Path(filename).suffix.lower()
    if ext not in doc_type.extensions:
        raise HTTPException(400, f"unsupported file type {ext}; allowed: {', '.join(doc_type.extensions)}")
    data = await file.read()
    if len(data) > settings.get("server.max_upload_mb", 50) * 1024 * 1024:
        raise HTTPException(413, "file too large")
    tag_map = _parse_tags(tags)
    if doc_type.required_any_tags and not any(tag_map.get(k) for k in doc_type.required_any_tags):
        raise HTTPException(400, f"at least one tag of {', '.join(doc_type.required_any_tags)} is required")
    # an empty version is resolved in service.create_document: next version of the PCB's BOM history
    version = version.strip() if doc_type.versioned else ""

    stored = await run_in_threadpool(service.store_file, doc_type, filename, data)
    try:
        parsed = await run_in_threadpool(doc_type.parse, stored)
    except Exception as exc:
        stored.unlink(missing_ok=True)
        log.warning("parse failed for %s: %s", filename, exc)
        raise HTTPException(422, f"could not parse document: {exc}")
    for kind, names in parsed.suggested_tags.items():
        if kind in doc_type.tag_kinds:
            tag_map.setdefault(kind, [])
            tag_map[kind] += [n for n in names if n not in tag_map[kind]]
    doc_id = await run_in_threadpool(
        lambda: service.create_document(
            doc_type, filename=filename, stored=stored, parsed=parsed, name=name.strip() or Path(filename).stem,
            version=version, description=description, creator=creator, tags=tag_map))
    return {"id": doc_id, "rows": len(parsed.rows), "warnings": parsed.warnings, "meta": parsed.meta}


@router.get("/{type_id}/{doc_id}")
def view(type_id: str, doc_id: int, _: Session = Depends(require_session)) -> dict:
    d = service.get_document(_type(type_id), doc_id)
    if not d:
        raise HTTPException(404, "document not found")
    d.pop("file_path", None)
    return d


class DocUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    creator: str | None = None
    tags: dict[str, list[str]] | None = None
    meta: dict[str, str] | None = None


@router.patch("/{type_id}/{doc_id}")
def edit(type_id: str, doc_id: int, body: DocUpdate, _: Session = Depends(require_session)) -> dict:
    doc_type = _type(type_id)
    if body.tags is not None and doc_type.required_any_tags and not any(body.tags.get(k) for k in doc_type.required_any_tags):
        raise HTTPException(400, f"at least one tag of {', '.join(doc_type.required_any_tags)} is required")
    if not service.update_document(doc_type, doc_id, name=body.name, description=body.description,
                                   creator=body.creator, tags=body.tags, meta=body.meta):
        raise HTTPException(404, "document not found")
    return service.get_document(doc_type, doc_id) | {"file_path": None}


@router.delete("/{type_id}/{doc_id}")
def remove(type_id: str, doc_id: int, _: Session = Depends(require_session)) -> dict:
    if not service.delete_document(_type(type_id), doc_id):
        raise HTTPException(404, "document not found")
    return {"ok": True}


@router.get("/{type_id}/{doc_id}/file")
def original_file(type_id: str, doc_id: int, _: Session = Depends(require_session)) -> FileResponse:
    d = service.get_document(_type(type_id), doc_id)
    if not d:
        raise HTTPException(404, "document not found")
    return FileResponse(settings.path("files_dir") / d["file_path"], filename=d["original_filename"])
