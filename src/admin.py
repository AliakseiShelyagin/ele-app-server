"""Super-user API: config.json editing, logs, background computation status/history."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body, Depends, HTTPException

from . import agents, db, jobs
from .auth import Session, require_superuser, store
from .logging_setup import tail
from .settings import settings

log = logging.getLogger("admin")
router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/config")
def get_config(_: Session = Depends(require_superuser)) -> dict:
    return settings.snapshot()


@router.put("/config")
def put_config(new: dict = Body(...), su: Session = Depends(require_superuser)) -> dict:
    try:
        settings.replace(new)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    log.info("config.json updated by %s", su.client_id)
    return {"ok": True, "note": "most values apply immediately; server.* and paths.* need a restart"}


@router.get("/logs")
def logs(lines: int = 0, _: Session = Depends(require_superuser)) -> dict:
    n = lines or settings.get("logging.admin_tail_lines", 500)
    return {"lines": tail(min(n, 5000))}


@router.get("/jobs")
def job_history(status: str | None = None, limit: int = 200, _: Session = Depends(require_superuser)) -> dict:
    return {"stats": jobs.stats(), "jobs": jobs.list_jobs(min(limit, 1000), status)}


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: int, _: Session = Depends(require_superuser)) -> dict:
    with db.connection() as con:
        r = con.execute("SELECT kind, payload FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not r:
        raise HTTPException(404, "job not found")
    return {"job_id": jobs.enqueue(r["kind"], db.loads(r["payload"], {}), dedupe=True)}


@router.get("/status")
def status(_: Session = Depends(require_superuser)) -> dict:
    with db.connection() as con:
        comp = {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) n FROM components GROUP BY status")}
        docs = {r["doc_type"]: r["n"] for r in con.execute("SELECT doc_type, COUNT(*) n FROM documents GROUP BY doc_type")}
    return {
        "active_clients": store.active_clients(),
        "jobs": jobs.stats(),
        "components": comp,
        "documents": docs,
        "agents_available": agents.available(),
        "sources": {s: bool(settings.secret(k)) for s, k in (("mouser", "MOUSER_API_KEY"), ("digikey", "DIGIKEY_CLIENT_ID"))},
        "exposure": settings.get("exposure"),
    }
