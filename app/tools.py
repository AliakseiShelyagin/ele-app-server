"""Tool registry. A tool = an id, a title and the API routers it needs.

Adding a tool: create its module with a FastAPI `router`, add an entry to TOOLS, add
its id to config.json -> tools.enabled, and add the matching screen in the app's
lib/tools/registry.dart. Disabled tools are not mounted and not shown in the app.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Depends

from .auth import Session, require_session
from .components.router import router as components_router
from .documents.router import router as documents_router
from .scanner.router import router as scanner_router
from .settings import settings


@dataclass(frozen=True)
class Tool:
    tool_id: str
    title: str
    routers: tuple[APIRouter, ...]


TOOLS: dict[str, Tool] = {t.tool_id: t for t in (
    Tool("component_scanner", "Component scanner", (scanner_router, components_router)),
    Tool("bom_storage", "BOM storage", (documents_router,)),
    Tool("purchase_lists", "Purchase lists", (documents_router,)),
    Tool("component_index", "Component index", (components_router,)),
)}


def enabled_tools() -> list[Tool]:
    return [TOOLS[t] for t in settings.get("tools.enabled", []) if t in TOOLS]


def routers() -> list[APIRouter]:
    seen: list[APIRouter] = []
    for tool in enabled_tools():
        for r in tool.routers:
            if r not in seen:
                seen.append(r)
    return seen


manifest_router = APIRouter(prefix="/api/tools", tags=["tools"])


@manifest_router.get("")
def manifest(_: Session = Depends(require_session)) -> list[dict]:
    return [{"id": t.tool_id, "title": t.title} for t in enabled_tools()]
