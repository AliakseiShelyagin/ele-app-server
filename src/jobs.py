"""Background job queue persisted in SQLite, executed by one worker thread.

Long computations (component indexing) run here so API requests never wait on them.
Job history stays in the `jobs` table and is visible to the super user.
"""
from __future__ import annotations

import logging
import threading
import traceback
from typing import Any, Callable

from . import db
from .settings import settings

log = logging.getLogger("jobs")


class JobContext:
    def __init__(self, job_id: int, payload: dict):
        self.job_id = job_id
        self.payload = payload

    def progress(self, fraction: float) -> None:
        with db.connection() as con:
            con.execute("UPDATE jobs SET progress=? WHERE id=?", (max(0.0, min(1.0, fraction)), self.job_id))


Handler = Callable[[JobContext], dict]
_handlers: dict[str, Handler] = {}
_wake = threading.Event()
_stop = threading.Event()
_thread: threading.Thread | None = None


def register_handler(kind: str, handler: Handler) -> None:
    _handlers[kind] = handler


def enqueue(kind: str, payload: dict[str, Any], dedupe: bool = True) -> int:
    with db.transaction() as con:
        if dedupe:
            row = con.execute("SELECT id FROM jobs WHERE kind=? AND payload=? AND status='queued'",
                              (kind, db.dumps(payload))).fetchone()
            if row:
                return row["id"]
        cur = con.execute("INSERT INTO jobs(kind, payload, created_at) VALUES (?,?,?)",
                          (kind, db.dumps(payload), db.now()))
        job_id = cur.lastrowid
    _wake.set()
    return job_id


def _claim() -> tuple[int, str, dict] | None:
    with db.transaction() as con:
        row = con.execute("SELECT id, kind, payload FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if not row:
            return None
        con.execute("UPDATE jobs SET status='running', started_at=?, progress=0 WHERE id=?", (db.now(), row["id"]))
        return row["id"], row["kind"], db.loads(row["payload"], {})


def _run_one() -> bool:
    claimed = _claim()
    if not claimed:
        return False
    job_id, kind, payload = claimed
    handler = _handlers.get(kind)
    try:
        if handler is None:
            raise RuntimeError(f"no handler for job kind {kind}")
        log.info("job %s (%s) started", job_id, kind)
        result = handler(JobContext(job_id, payload)) or {}
        with db.connection() as con:
            con.execute("UPDATE jobs SET status='done', result=?, progress=1, finished_at=? WHERE id=?",
                        (db.dumps(result), db.now(), job_id))
        log.info("job %s (%s) done: %s", job_id, kind, result)
    except Exception as exc:  # a failing job must never kill the worker
        log.error("job %s (%s) failed: %s\n%s", job_id, kind, exc, traceback.format_exc())
        with db.connection() as con:
            con.execute("UPDATE jobs SET status='failed', error=?, finished_at=? WHERE id=?",
                        (str(exc)[:2000], db.now(), job_id))
    return True


def _loop() -> None:
    while not _stop.is_set():
        try:
            while not _stop.is_set() and _run_one():
                pass
        except Exception:  # database hiccup - retry after the poll interval
            log.exception("job worker error")
        _wake.wait(settings.get("indexer.poll_interval_s", 2.0))
        _wake.clear()


def start_worker() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="job-worker", daemon=True)
    _thread.start()


def stop_worker() -> None:
    _stop.set()
    _wake.set()
    if _thread:
        _thread.join(timeout=10)


def run_pending_now() -> None:
    """Synchronously drain the queue (tests / CLI)."""
    while _run_one():
        pass


def list_jobs(limit: int = 200, status: str | None = None) -> list[dict]:
    sql = "SELECT * FROM jobs"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with db.connection() as con:
        rows = [dict(r) for r in con.execute(sql, args)]
    for r in rows:
        r["payload"] = db.loads(r["payload"], {})
        r["result"] = db.loads(r["result"], {})
    return rows


def stats() -> dict:
    with db.connection() as con:
        return {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
