"""Component indexer - background job handlers (plan 4).

  0. data preparation   - collect names/descriptions/footprints from every document row
  1. deterministic      - keyword extraction + official distributor APIs
  2. agent processing   - classifier then summarizer (cheap models via app.agents)
  3. storing            - component row (+ aliases), image <= 200 px, links from rows

Runs in the job worker thread, never in a request.
"""
from __future__ import annotations

import io
import json
import logging
import sqlite3
from string import Template

from .. import agents, db, jobs
from ..settings import settings
from ..text_utils import clean, norm_part
from . import extract
from .sources import SourceResult, download_image, lookup_all

log = logging.getLogger("indexer")


# ---- step 0: data preparation -----------------------------------------------------
def row_identity(row: sqlite3.Row) -> tuple[str, str]:
    """(display part number, key) of a document row; key '' means 'not a real part'."""
    for name in (row["manufacturer_part"], row["part_number"]):
        name = clean(name)
        if name and not extract.is_generic_name(name):
            return name, norm_part(name)
    return "", ""


def find_component(con: sqlite3.Connection, key: str) -> int | None:
    r = con.execute("SELECT id FROM components WHERE key=?", (key,)).fetchone()
    if r:
        return r["id"]
    r = con.execute("SELECT component_id FROM component_aliases WHERE alias_norm=? AND kind IN ('mpn','part_number') "
                    "LIMIT 1", (key,)).fetchone()
    return r["component_id"] if r else None


def add_alias(con: sqlite3.Connection, component_id: int, alias: str, kind: str, supplier: str = "") -> None:
    alias = clean(alias)
    if alias:
        con.execute("INSERT OR IGNORE INTO component_aliases(component_id, alias, alias_norm, kind, supplier) "
                    "VALUES (?,?,?,?,?)", (component_id, alias, norm_part(alias), kind, supplier))


def get_or_create_component(con: sqlite3.Connection, name: str, key: str, manufacturer: str = "") -> tuple[int, bool]:
    cid = find_component(con, key)
    if cid:
        return cid, False
    t = db.now()
    cur = con.execute("INSERT INTO components(key, part_number, manufacturer, created_at, updated_at) VALUES (?,?,?,?,?)",
                      (key, name, manufacturer or extract.UNKNOWN, t, t))
    add_alias(con, cur.lastrowid, name, "mpn")
    return cur.lastrowid, True


def evidence_for(con: sqlite3.Connection, component_id: int) -> extract.Evidence:
    comp = con.execute("SELECT * FROM components WHERE id=?", (component_id,)).fetchone()
    ev = extract.Evidence(names=[comp["part_number"]])
    if comp["manufacturer"] and comp["manufacturer"] != extract.UNKNOWN:
        ev.manufacturer = comp["manufacturer"]
    for a in con.execute("SELECT alias FROM component_aliases WHERE component_id=?", (component_id,)):
        if a["alias"] not in ev.names:
            ev.names.append(a["alias"])
    for r in con.execute("SELECT description, reference_designators, extra FROM document_rows WHERE component_id=?",
                         (component_id,)):
        if clean(r["description"]) and r["description"] not in ev.descriptions:
            ev.descriptions.append(clean(r["description"]))
        extra = db.loads(r["extra"], {})
        for k, v in extra.items():
            if k.lower() in ("footprint", "package", "case") and v not in ev.footprints:
                ev.footprints.append(v)
            if k.lower() == "manufacturer" and not ev.manufacturer:
                ev.manufacturer = v
        ev.designators += [d.strip() for d in (r["reference_designators"] or "").split(",") if d.strip()][:20]
    user = db.loads(comp["user_data"], {})  # component added by hand
    if clean(user.get("description")):
        ev.descriptions.insert(0, clean(user["description"]))
    if clean(user.get("footprint")):
        ev.footprints.insert(0, clean(user["footprint"]))
    if clean(user.get("manufacturer")) and not ev.manufacturer:
        ev.manufacturer = clean(user["manufacturer"])
    return ev


# ---- step 2: agents -------------------------------------------------------------------
# Prompt templates live in config.json -> agents.prompts ($types / $keys placeholders).
def _prompt(name: str, **values: str) -> str:
    return Template(settings.get(f"agents.prompts.{name}", "")).safe_substitute(**values)


def run_agents(ev: extract.Evidence, det_types: list[str], det_params: dict) -> dict | None:
    if not agents.available():
        return None
    lim = settings.get("agents.input_limits", {})
    attrs = dict(list(ev.attributes.items())[: lim.get("attributes", 80)])
    data = {
        "names": ev.names[: lim.get("names", 10)], "manufacturer": ev.manufacturer or extract.UNKNOWN,
        "descriptions": ev.descriptions[: lim.get("descriptions", 12)],
        "footprints": ev.footprints[: lim.get("footprints", 6)],
        "designators": sorted(set(ev.designators))[:20],
        "distributor_categories": ev.categories, "distributor_parameters": attrs,
        "keyword_extraction": {"types": det_types, "params": det_params},
    }
    blob = json.dumps(data, ensure_ascii=False)
    try:
        cls = agents.Agent("component_classifier").json(
            _prompt("component_classifier", types=", ".join(extract.ALL_TYPES)), blob)
        types = [t for t in (cls.get("types") or []) if t in extract.ALL_TYPES][:3] if isinstance(cls, dict) else []
        types = types or det_types
        keys = extract.template_for(types)
        summ = agents.Agent("component_summarizer").json(
            _prompt("component_summarizer", keys=", ".join(keys)), json.dumps({"types": types, **data}, ensure_ascii=False))
        if not isinstance(summ, dict):
            return None
        params = summ.get("params") if isinstance(summ.get("params"), dict) else {}
        return {
            "types": types,
            "manufacturer": clean(summ.get("manufacturer")) or extract.UNKNOWN,
            "summary": clean(summ.get("summary"))[:60],
            "description": clean(summ.get("description"))[:600],
            "params": {clean(k): (v if isinstance(v, (dict, list)) else clean(v) or extract.UNKNOWN)
                       for k, v in params.items() if clean(k)},
        }
    except (agents.AgentError, agents.AgentUnavailable) as exc:
        log.warning("agent processing failed: %s", exc)
        return None


def find_image_urls(part_number: str, manufacturer: str, types: list[str]) -> list[str]:
    """Photo search (plan 9): the "image_finder" agent searches the web for product photos of
    this exact part. Returns candidate URLs; each is checked by downloading it."""
    cfg = settings.get("indexer.image_search", {})
    if not (cfg.get("enabled") and agents.available()):
        return []
    query = {"part_number": part_number, "manufacturer": manufacturer, "types": types}
    try:
        out = agents.Agent("image_finder").json(_prompt("image_finder"), json.dumps(query, ensure_ascii=False))
    except (agents.AgentError, agents.AgentUnavailable) as exc:
        log.info("image search for %s failed: %s", part_number, exc)
        return []
    urls = out.get("image_urls") if isinstance(out, dict) else out
    if not isinstance(urls, list):
        return []
    return [u for u in (clean(x) for x in urls) if u.startswith(("http://", "https://"))][: cfg.get("max_candidates", 4)]


def icon_for(types: list[str]) -> str:
    """Type icon stored with the component, so every part has an icon without any web search."""
    icons = settings.get("indexer.type_icons", {})
    for t in types:
        if t in icons:
            return icons[t]
    return settings.get("indexer.default_icon", "unknown")


# ---- step 3: storing ------------------------------------------------------------------
def _save_image(component_id: int, data: bytes) -> str:
    from PIL import Image

    max_px = settings.get("indexer.image_max_px", 200)
    img = Image.open(io.BytesIO(data))
    if min(img.size) < settings.get("indexer.image_search.min_side_px", 60):
        raise ValueError(f"image too small {img.size}")
    img = img.convert("RGBA") if img.mode in ("P", "LA", "RGBA") else img.convert("RGB")
    if max(img.size) > max_px:
        img.thumbnail((max_px, max_px))
    folder = settings.path("images_dir")
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{component_id}.png"
    img.save(folder / name, "PNG", optimize=True)
    return name


def analyse(part_number: str, ev: extract.Evidence, datasheet: str = "", find_image: bool = True) -> dict:
    """Steps 1-2 for one part: sources, keyword extraction, agents. Pure: stores nothing.

    Used by the indexer and by the scanner's live lookup (previews that are not in the index yet)."""
    results, errors = lookup_all(part_number)
    image_url = ""
    for res in results:
        ev.descriptions.append(res.description)
        ev.categories += [c for c in res.categories if c not in ev.categories]
        for k, v in res.attributes.items():
            ev.attributes.setdefault(k, v)
        ev.manufacturer = ev.manufacturer or res.manufacturer
        image_url = image_url or res.image_url
        datasheet = datasheet or res.datasheet_url
    ev.manufacturer = ev.manufacturer or extract.manufacturer_from_name(part_number)
    det_types = extract.classify(ev)
    det_params = extract.extract_params(ev, det_types)

    ai = run_agents(ev, det_types, det_params)
    if ai:
        types = ai["types"]
        params = ai["params"]
        for k, v in det_params.items():  # keyword hits fill what the agent left unknown
            if params.get(k) in (None, "", extract.UNKNOWN):
                params[k] = v
        manufacturer = ai["manufacturer"] if ai["manufacturer"] != extract.UNKNOWN else (ev.manufacturer or extract.UNKNOWN)
        summary = ai["summary"] or extract.summary_line(types, params)
        description = ai["description"] or (ev.descriptions[0] if ev.descriptions else "")
    else:
        types, params = det_types, det_params
        manufacturer = ev.manufacturer or extract.UNKNOWN
        summary = extract.summary_line(types, params)
        description = next((d for d in ev.descriptions if d), "")
    params = extract.fill_unknown(params, types)
    image_urls = [image_url] if image_url else []
    if not image_urls and types and find_image:  # no distributor photo: search the web (identified parts only)
        image_urls = find_image_urls(part_number, manufacturer, types)
    known = sum(1 for v in params.values() if v != extract.UNKNOWN)
    # indexed: confirmed by an online source or the agent; partial: offline keyword data only;
    # no_data: nothing known yet (stays "Unknown"); "failed" is reserved for errors.
    status = "indexed" if types and (results or ai) and known else ("partial" if types or known else "no_data")
    return {
        "manufacturer": manufacturer, "part_types": types, "summary": summary, "description": description,
        "params": params, "datasheet_url": datasheet or "", "image_urls": image_urls, "icon": icon_for(types),
        "status": status, "sources": [r.source for r in results] + (["agent"] if ai else []),
        "errors": errors, "supplier_parts": [(r.supplier_part, r.source) for r in results if r.supplier_part],
    }


def store_analysis(component_id: int, a: dict, extra_sources: list[str], image_file: str = "") -> None:
    """Step 3: write an analysis into the component row (image <= 200 px, supplier aliases)."""
    for url in [] if image_file else a.get("image_urls", []):  # first URL that is a real image wins
        raw = download_image(url)
        if not raw:
            continue
        try:
            image_file = _save_image(component_id, raw)
            break
        except ValueError as exc:  # too small, not a picture of a part
            log.info("image %s for component %s rejected: %s", url, component_id, exc)
        except Exception as exc:
            log.info("bad image %s for component %s: %s", url, component_id, exc)
    with db.transaction() as con:
        con.execute(
            "UPDATE components SET manufacturer=?, part_types=?, summary=?, description=?, params=?, datasheet_url=?,"
            " image_file=?, icon=?, sources=?, status=?, error=?, updated_at=? WHERE id=?",
            (a["manufacturer"], db.dumps(a["part_types"]), a["summary"], a["description"], db.dumps(a["params"]),
             a["datasheet_url"], image_file, a["icon"], db.dumps(extra_sources + a["sources"]), a["status"],
             "; ".join(a["errors"])[:1000], db.now(), component_id))
        for supplier_part, source in a["supplier_parts"]:
            add_alias(con, component_id, supplier_part, "supplier", source)


def fetch_image(component_id: int) -> bool:
    """Photo search for a stored component without a photo (e.g. added from a scanner preview)."""
    with db.connection() as con:
        r = con.execute("SELECT part_number, manufacturer, part_types, image_file FROM components WHERE id=?",
                        (component_id,)).fetchone()
    if not r or r["image_file"]:
        return bool(r and r["image_file"])
    types = db.loads(r["part_types"], [])
    urls = find_image_urls(r["part_number"], r["manufacturer"], types) if types else []
    for url in urls:
        raw = download_image(url)
        try:
            name = _save_image(component_id, raw) if raw else ""
        except Exception as exc:
            log.info("image %s for component %s rejected: %s", url, component_id, exc)
            continue
        if name:
            with db.connection() as con:
                con.execute("UPDATE components SET image_file=? WHERE id=?", (name, component_id))
            return True
    return False


def index_component(component_id: int) -> str:
    with db.connection() as con:
        comp = con.execute("SELECT * FROM components WHERE id=?", (component_id,)).fetchone()
        if not comp:
            return "missing"
        con.execute("UPDATE components SET status='indexing' WHERE id=?", (component_id,))
        ev = evidence_for(con, component_id)
    a = analyse(comp["part_number"], ev, comp["datasheet_url"])
    store_analysis(component_id, a, ["documents"], comp["image_file"])
    log.info("indexed %s -> %s (%s) [%s]", comp["part_number"], a["summary"], a["status"], ",".join(a["sources"]))
    return a["status"]


def _needs_index(con: sqlite3.Connection, component_id: int) -> bool:
    r = con.execute("SELECT status, updated_at FROM components WHERE id=?", (component_id,)).fetchone()
    if not r:
        return False
    if r["status"] in ("pending", "indexing"):
        return True
    if r["status"] in ("failed", "partial", "no_data"):
        return db.now() - r["updated_at"] > settings.get("indexer.reindex_failed_after_h", 72) * 3600
    return False


def link_document(document_id: int) -> list[int]:
    """Create/find components for every row of a document and link them. Returns ids to index."""
    to_index: list[int] = []
    with db.transaction() as con:
        rows = con.execute("SELECT * FROM document_rows WHERE document_id=?", (document_id,)).fetchall()
        for row in rows:
            name, key = row_identity(row)
            if not key:
                continue
            manufacturer = db.loads(row["extra"], {}).get("Manufacturer", "")
            cid, _ = get_or_create_component(con, name, key, manufacturer)
            for alias, kind in ((row["part_number"], "part_number"), (row["manufacturer_part"], "mpn")):
                if alias and not extract.is_generic_name(alias):
                    add_alias(con, cid, alias, kind)
            if row["supplier_part"]:
                add_alias(con, cid, row["supplier_part"], "supplier", row["supplier"])
            con.execute("UPDATE document_rows SET component_id=? WHERE id=?", (cid, row["id"]))
            if cid not in to_index and _needs_index(con, cid):
                to_index.append(cid)
    return to_index


def handle_index_document(ctx: jobs.JobContext) -> dict:
    doc_id = int(ctx.payload["document_id"])
    ids = link_document(doc_id)
    counts: dict[str, int] = {}
    for i, cid in enumerate(ids):
        try:
            status = index_component(cid)
        except Exception as exc:  # keep going with the other parts
            log.exception("indexing component %s failed", cid)
            with db.connection() as con:
                con.execute("UPDATE components SET status='failed', error=?, updated_at=? WHERE id=?",
                            (str(exc)[:500], db.now(), cid))
            status = "failed"
        counts[status] = counts.get(status, 0) + 1
        ctx.progress((i + 1) / max(1, len(ids)))
    return {"document_id": doc_id, "indexed": len(ids), "status": counts}


def handle_index_component(ctx: jobs.JobContext) -> dict:
    cid = int(ctx.payload["component_id"])
    return {"component_id": cid, "status": index_component(cid)}


def add_manual(part_number: str, manufacturer: str = "", description: str = "", footprint: str = "",
               aliases: list[str] | None = None) -> tuple[int, bool]:
    """Add a component by hand (component index viewer). Returns (id, created)."""
    name = clean(part_number)
    if not name:
        raise ValueError("part number is required")
    key = norm_part(name)
    with db.transaction() as con:
        cid, created = get_or_create_component(con, name, key, clean(manufacturer))
        user = {k: clean(v) for k, v in (("manufacturer", manufacturer), ("description", description),
                                          ("footprint", footprint)) if clean(v)}
        if user:
            merged = db.loads(con.execute("SELECT user_data FROM components WHERE id=?", (cid,)).fetchone()[0], {})
            merged.update(user)
            con.execute("UPDATE components SET user_data=?, status='pending' WHERE id=?", (db.dumps(merged), cid))
        for alias in aliases or []:
            add_alias(con, cid, alias, "part_number")
    jobs.enqueue("index_component", {"component_id": cid})
    log.info("component %s added by hand (created=%s)", name, created)
    return cid, created


def register_scanned(mpn: str, manufacturer: str = "") -> int | None:
    """A label told us a manufacturer part number we have never seen: add and index it."""
    name = clean(mpn)
    if not name or extract.is_generic_name(name):
        return None
    with db.transaction() as con:
        cid, created = get_or_create_component(con, name, norm_part(name), manufacturer)
    if created:
        jobs.enqueue("index_component", {"component_id": cid})
    return cid


jobs.register_handler("index_document", handle_index_document)
jobs.register_handler("index_component", handle_index_component)
