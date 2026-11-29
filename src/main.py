"""FastAPI application. Run: python -m src  (or uvicorn src.main:app)."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import admin, auth, db, jobs, tags, tools
from .components import indexer  # noqa: F401  (registers job handlers)
from .logging_setup import setup_logging
from .settings import settings

log = logging.getLogger("main")
PLACEHOLDER_CLIENT_KEY = "12345"  # the public default_client_key of app/assets/config.json
VERSION = "0.1.0"


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup_logging()
    for key in ("data_dir", "files_dir", "logs_dir"):
        settings.path(key).mkdir(parents=True, exist_ok=True)
    db.init_db()
    key = settings.secret("ELE_CLIENT_KEY")  # only from .env / environment, never config.json
    if not key:
        log.warning("ELE_CLIENT_KEY is not set (server/.env) - clients cannot connect")
    elif key == PLACEHOLDER_CLIENT_KEY:
        log.warning("ELE_CLIENT_KEY is the public placeholder of the app config - set a real key in server/.env")
    if not auth.superuser_hash():
        log.warning("ELE_SUPERUSER_PASSWORD_HASH is not set (server/.env) - super user mode is disabled")
    if settings.get("indexer.enabled", True):
        jobs.start_worker()
    log.info("server %s started, tools: %s", VERSION, [t.tool_id for t in tools.enabled_tools()])
    yield
    jobs.stop_worker()
    log.info("server stopped")


def create_app() -> FastAPI:
    app = FastAPI(title="ele-toolkit server", version=VERSION, lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=settings.get("server.cors_origins", ["*"]),
                       allow_methods=["*"], allow_headers=["*"])

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "version": VERSION}

    app.include_router(auth.router)
    app.include_router(tags.router)
    app.include_router(admin.router)
    app.include_router(tools.manifest_router)
    for r in tools.routers():
        app.include_router(r)
    return app


app = create_app()
