"""Rotating file + console logging. The log file is readable by the super user."""
from __future__ import annotations

import logging
import logging.handlers
from collections import deque
from pathlib import Path

from .settings import settings

_configured = False


def log_file() -> Path:
    return settings.path("logs_dir") / settings.get("logging.file", "server.log")


def setup_logging() -> None:
    global _configured
    if _configured:
        return
    logs_dir = settings.path("logs_dir")
    logs_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(settings.get("logging.level", "INFO"))
    fh = logging.handlers.RotatingFileHandler(
        log_file(),
        maxBytes=settings.get("logging.max_bytes", 2_000_000),
        backupCount=settings.get("logging.backups", 5),
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(ch)
    _configured = True


def tail(lines: int) -> list[str]:
    path = log_file()
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        return [ln.rstrip("\n") for ln in deque(f, maxlen=lines)]
