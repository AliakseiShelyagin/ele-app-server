"""Live component lookup for the scanner (plan 8).

When a scan finds nothing in the index, the scanned strings are looked at right away:

  1. fast step (in the request): rank the strings - longer first, strings without letters
     last - and decide which of them are component part numbers. A cheap heuristic always
     runs; the small "part_detector" agent confirms it when agents are available.
  2. detail step (background threads): each candidate gets a *preview*: the same analysis as
     the indexer (sources, keyword extraction, agents), but nothing is stored in the index.
  3. the user may add a preview to the index ("+"), which stores the analysis as a component.

Previews live in memory for scanner.live_lookup.preview_ttl_s (single server process).
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .. import agents, db
from ..settings import settings
from ..text_utils import clean, norm_part
from . import extract
from .indexer import (_prompt, add_alias, analyse, fetch_image, find_component, get_or_create_component, icon_for,
                      store_analysis)

log = logging.getLogger("live_lookup")

_DISTRIBUTOR_PREFIX = re.compile(r"^\d{2,4}-(?=[A-Z0-9])", re.I)
_DISTRIBUTOR_SUFFIX = re.compile(r"(-?(CT|TR|DKR)?-ND|-REEL|/TR)$", re.I)
# URLs and label fields: a field word followed only by a number ("LOT12", "QTY: 100", "SN 4711").
# "SN74HC00N" stays a part (letters after the digits).
_NOT_A_PART = re.compile(r"^(https?:|www\.)|\.(com|net|org|pl|de)\b|^(QTY|LOT|DATE|DC|PO|REV|S/?N)[\s:#.-]*\d+$", re.I)


def _cfg(key: str, default):
    return settings.get(f"scanner.live_lookup.{key}", default)


# ---- step 1: fast detection ---------------------------------------------------------------
def priority(s: str) -> tuple[int, int]:
    """Sort key: strings with letters first, then the longer string first."""
    return (0 if re.search(r"[A-Za-z]", s) else 1, -len(s))


def rank(strings: list[str]) -> list[str]:
    seen, out = set(), []
    for s in strings:
        c = clean(s)
        if c and norm_part(c) not in seen:
            seen.add(norm_part(c))
            out.append(c)
    return sorted(out, key=priority)


def strip_distributor(s: str) -> str:
    return _DISTRIBUTOR_SUFFIX.sub("", _DISTRIBUTOR_PREFIX.sub("", s))


def looks_like_part(s: str) -> bool:
    """Cheap heuristic: a manufacturer part number has letters and digits, no prose, sane length."""
    s = clean(s)
    if not (_cfg("min_length", 4) <= len(s) <= _cfg("max_length", 40)):
        return False
    if len(s.split()) > 2 or _NOT_A_PART.search(s):
        return False
    if not re.search(r"[A-Za-z]", s) or not re.search(r"\d", s):
        return False
    if extract.is_generic_name(s):
        return False
    letters = sum(ch.isalpha() for ch in s)
    return letters / len(s) <= 0.85  # long words with one digit are rarely part numbers


def _agent_detect(strings: list[str]) -> list[dict] | None:
    """Ask the fast agent which strings are part numbers. None when unavailable or failed."""
    if not (_cfg("use_agent", True) and agents.available()):
        return None
    try:
        out = agents.Agent("part_detector").json(
            _prompt("part_detector", types=", ".join(extract.ALL_TYPES)), json.dumps(strings, ensure_ascii=False))
    except (agents.AgentError, agents.AgentUnavailable) as exc:
        log.info("part detector unavailable: %s", exc)
        return None
    items = out.get("items") if isinstance(out, dict) else out
    if not isinstance(items, list):
        return None
    found = []
    for it in items:
        if not isinstance(it, dict) or not it.get("is_part_number"):
            continue
        pn = clean(it.get("part_number") or it.get("string"))
        if pn:
            t = clean(it.get("type"))
            found.append({"part_number": pn, "query": clean(it.get("string")) or pn,
                          "manufacturer": clean(it.get("manufacturer")),
                          "types": [t] if t in extract.ALL_TYPES else []})
    return found


def detect(strings: list[str]) -> list[dict]:
    """Ranked part-number candidates: [{part_number, query, manufacturer, types}]."""
    ranked = rank(strings)[: _cfg("max_strings", 12)]
    heuristic = []
    for s in ranked:
        pn = strip_distributor(s)
        if looks_like_part(pn):
            heuristic.append({"part_number": pn, "query": s, "manufacturer": "", "types": []})
    agent = _agent_detect(ranked) if ranked else None
    found = agent if agent is not None else heuristic
    # keep the scan priority (longer first, digit-only last) and drop duplicates
    order = {norm_part(s): i for i, s in enumerate(ranked)}
    found.sort(key=lambda c: order.get(norm_part(c["query"]), len(order)))
    seen, out = set(), []
    for c in found:
        key = norm_part(c["part_number"])
        if key and key not in seen:
            seen.add(key)
            out.append(c)
    return out[: _cfg("max_candidates", 5)]


# ---- step 2: previews ------------------------------------------------------------------------
class _Previews:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}
        self._pool: ThreadPoolExecutor | None = None

    def pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=_cfg("workers", 3), thread_name_prefix="preview")
            return self._pool

    def put(self, item: dict) -> None:
        with self._lock:
            ttl = _cfg("preview_ttl_s", 3600)
            now = time.time()
            for k in [k for k, v in self._items.items() if now - v["_created"] > ttl]:
                del self._items[k]
            self._items[item["preview_id"]] = item

    def get(self, pid: str) -> dict | None:
        with self._lock:
            item = self._items.get(pid)
            return dict(item) if item else None

    def update(self, pid: str, **values) -> None:
        with self._lock:
            if pid in self._items:
                self._items[pid].update(values)


previews = _Previews()


def public(item: dict) -> dict:
    """Preview in the shape of a component (GET /api/components/{id}) with id 0."""
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _run_preview(pid: str) -> None:
    item = previews.get(pid)
    if not item:
        return
    previews.update(pid, status="indexing")
    try:
        ev = extract.Evidence(names=[item["part_number"]])
        if item["manufacturer"] not in ("", extract.UNKNOWN):
            ev.manufacturer = item["manufacturer"]
        a = analyse(item["part_number"], ev, find_image=False)  # photo search only once it is added
        previews.update(pid, _analysis=a, **{k: a[k] for k in (
            "manufacturer", "part_types", "summary", "description", "params", "datasheet_url", "icon", "status")},
            sources=a["sources"])
    except Exception as exc:
        log.exception("preview of %s failed", item["part_number"])
        previews.update(pid, status="failed", error=str(exc)[:300])


def lookup(strings: list[str]) -> list[dict]:
    """Fast step + start of the detail step. Candidates already in the index come back with their id."""
    out = []
    for c in detect(strings):
        with db.connection() as con:
            existing = find_component(con, norm_part(c["part_number"]))
        types = c["types"]
        item = {
            "id": existing or 0, "preview_id": secrets.token_hex(8), "in_index": existing is not None,
            "part_number": c["part_number"], "query": c["query"],
            "manufacturer": c["manufacturer"] or extract.UNKNOWN, "part_types": types,
            "summary": "", "description": "", "params": {}, "datasheet_url": "", "icon": icon_for(types),
            "status": "pending", "sources": [], "aliases": [], "has_image": False, "error": "",
            "usage": {"projects": [], "pcbs": [], "purchases": []}, "_created": time.time(),
        }
        out.append(public(item))  # snapshot before the background thread starts changing it
        previews.put(item)
        if existing is None:
            previews.pool().submit(_run_preview, item["preview_id"])
    return out


# ---- step 3: add to the index ---------------------------------------------------------------
def add_to_index(pid: str) -> int:
    """Store a preview as a component. A finished analysis is stored as is; otherwise it is indexed."""
    from .. import jobs

    item = previews.get(pid)
    if not item:
        raise KeyError(pid)
    name = item["part_number"]
    manufacturer = item["manufacturer"] if item["manufacturer"] != extract.UNKNOWN else ""
    with db.transaction() as con:
        cid, created = get_or_create_component(con, name, norm_part(name), manufacturer)
        if item["query"] and norm_part(item["query"]) != norm_part(name):
            add_alias(con, cid, item["query"], "supplier")
    a = item.get("_analysis")
    if created and a:
        store_analysis(cid, a, ["scanner"])
        previews.pool().submit(fetch_image, cid)  # photo search in the background
    elif created:
        jobs.enqueue("index_component", {"component_id": cid})
    previews.update(pid, id=cid, in_index=True)
    log.info("preview %s added to the index as %s (created=%s)", name, cid, created)
    return cid
