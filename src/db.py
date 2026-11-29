"""SQLite storage. One short-lived connection per request/job, WAL mode for concurrency.

SQLite comfortably handles the target load (<= 20 clients, a single background worker).
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator

from .settings import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS tags (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,              -- project | pcb | version | purchase
    name        TEXT NOT NULL,
    created_at  REAL NOT NULL,
    UNIQUE (kind, name COLLATE NOCASE)
);

CREATE TABLE IF NOT EXISTS documents (
    id                INTEGER PRIMARY KEY,
    doc_type          TEXT NOT NULL,        -- bom | purchase | ... (see app/documents)
    family_id         INTEGER,              -- versions of one document share a family (= id of first)
    name              TEXT NOT NULL,
    version           TEXT,
    description       TEXT NOT NULL DEFAULT '',
    creator           TEXT NOT NULL DEFAULT '',
    original_filename TEXT NOT NULL,
    stored_file       TEXT NOT NULL,
    uploaded_at       REAL NOT NULL,
    meta              TEXT NOT NULL DEFAULT '{}',   -- type-specific header fields (JSON)
    parse_status      TEXT NOT NULL DEFAULT 'ok',   -- ok | failed
    parse_error       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_documents_type ON documents(doc_type, family_id);

CREATE TABLE IF NOT EXISTS document_tags (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    tag_id      INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (document_id, tag_id)
);

CREATE TABLE IF NOT EXISTS document_rows (
    id                     INTEGER PRIMARY KEY,
    document_id            INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    position               INTEGER NOT NULL,
    part_number            TEXT NOT NULL DEFAULT '',
    manufacturer_part      TEXT NOT NULL DEFAULT '',
    reference_designators  TEXT NOT NULL DEFAULT '',
    supplier               TEXT NOT NULL DEFAULT '',
    supplier_part          TEXT NOT NULL DEFAULT '',
    price                  TEXT NOT NULL DEFAULT '',
    description            TEXT NOT NULL DEFAULT '',
    quantity               INTEGER,
    extra                  TEXT NOT NULL DEFAULT '{}',
    component_id           INTEGER REFERENCES components(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS ix_rows_doc ON document_rows(document_id);
CREATE INDEX IF NOT EXISTS ix_rows_component ON document_rows(component_id);

CREATE TABLE IF NOT EXISTS components (
    id            INTEGER PRIMARY KEY,
    key           TEXT NOT NULL UNIQUE,       -- normalized part number
    part_number   TEXT NOT NULL,
    manufacturer  TEXT NOT NULL DEFAULT 'Unknown',
    part_types    TEXT NOT NULL DEFAULT '[]', -- JSON list, e.g. ["capacitor","mlcc"]
    summary       TEXT NOT NULL DEFAULT '',   -- short line, e.g. "C, 10uF, 35V, X5R, 0805"
    description   TEXT NOT NULL DEFAULT '',
    params        TEXT NOT NULL DEFAULT '{}', -- JSON parameter tree
    datasheet_url TEXT NOT NULL DEFAULT '',
    image_file    TEXT NOT NULL DEFAULT '',
    icon          TEXT NOT NULL DEFAULT '',   -- type icon name (assets/icons/comp_<icon>.svg in the app)
    user_data     TEXT NOT NULL DEFAULT '{}', -- values entered when a component is added by hand
    sources       TEXT NOT NULL DEFAULT '[]',
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending | indexing | indexed | partial | no_data | failed
    error         TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS component_aliases (
    id           INTEGER PRIMARY KEY,
    component_id INTEGER NOT NULL REFERENCES components(id) ON DELETE CASCADE,
    alias        TEXT NOT NULL,
    alias_norm   TEXT NOT NULL,
    kind         TEXT NOT NULL,     -- mpn | part_number | supplier | scanned
    supplier     TEXT NOT NULL DEFAULT '',
    UNIQUE (alias_norm, component_id)
);
CREATE INDEX IF NOT EXISTS ix_alias_norm ON component_aliases(alias_norm);

-- tags assigned to a component by hand (component index); document tags stay on documents
CREATE TABLE IF NOT EXISTS component_tags (
    component_id INTEGER NOT NULL REFERENCES components(id) ON DELETE CASCADE,
    tag_id       INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (component_id, tag_id)
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'queued',   -- queued | running | done | failed
    payload     TEXT NOT NULL DEFAULT '{}',
    result      TEXT NOT NULL DEFAULT '{}',
    error       TEXT NOT NULL DEFAULT '',
    progress    REAL NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    started_at  REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status, id);
"""


def _connect() -> sqlite3.Connection:
    path = settings.path("database")
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 30000")
    return con


def _add_column(con: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """Tiny migration step for databases created by an older version."""
    if column not in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def init_db() -> None:
    con = _connect()
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript(SCHEMA)
        _add_column(con, "components", "icon", "TEXT NOT NULL DEFAULT ''")
        _add_column(con, "components", "user_data", "TEXT NOT NULL DEFAULT '{}'")
        # A job that was running when the server stopped will never finish: requeue it.
        con.execute("UPDATE jobs SET status='queued', started_at=NULL WHERE status='running'")
        con.execute("UPDATE components SET status='pending' WHERE status='indexing'")
    finally:
        con.close()


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    con = _connect()
    try:
        yield con
    finally:
        con.close()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    with connection() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise


def now() -> float:
    return time.time()


def loads(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
