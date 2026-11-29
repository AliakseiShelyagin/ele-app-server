"""Score-based component search used by the scanner and the text search (plan 5).

Priorities, highest first (weights in config.json -> search):
  exact string match (case-insensitive)          -> finishes the search
  exact after normalisation (no -, _, spaces, #) -> also counts as exact
  exact after stripping distributor decorations  (Mouser "595-", DigiKey "-ND", "CT-ND"...)
  scanned is a substring of a part name
  part name is a substring of scanned
  edit distance 1 / 2 / 3
  long common prefix
Scores of one component from several scanned strings are combined: best score plus a
small bonus per additional string that hit it.
"""
from __future__ import annotations

import re
import threading

from .. import db
from ..settings import settings
from ..text_utils import clean, norm_part

_DISTRIBUTOR_PREFIX = re.compile(r"^\d{2,4}-(?=[A-Z0-9])", re.I)
_DISTRIBUTOR_SUFFIX = re.compile(r"(-?(CT|TR|DKR)?-ND|-REEL|/TR)$", re.I)


class _AliasCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._marker: tuple = ()
        self.entries: list[tuple[int, str, str]] = []  # (component_id, alias upper, alias_norm)

    def get(self) -> list[tuple[int, str, str]]:
        with db.connection() as con:
            marker = tuple(con.execute("SELECT COUNT(*), COALESCE(MAX(id),0) FROM component_aliases").fetchone())
            with self._lock:
                if marker != self._marker:
                    entries = [(r["component_id"], clean(r["alias"]).upper(), r["alias_norm"])
                               for r in con.execute("SELECT component_id, alias, alias_norm FROM component_aliases")]
                    for r in con.execute("SELECT id, part_number, key FROM components"):
                        entries.append((r["id"], clean(r["part_number"]).upper(), r["key"]))
                    self.entries = list(dict.fromkeys(entries))
                    self._marker = marker
                return self.entries


_cache = _AliasCache()


def levenshtein(a: str, b: str, limit: int) -> int:
    """Edit distance, or limit+1 as soon as it is certain to exceed limit."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        best = cur[0]
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            best = min(best, cur[j])
        if best > limit:
            return limit + 1
        prev = cur
    return prev[-1]


def score_pair(query: str, q_norm: str, q_stripped: str, alias_upper: str, alias_norm: str) -> tuple[float, str]:
    cfg = settings.get("search")
    if not alias_norm or not q_norm:
        return 0.0, ""
    if query == alias_upper:
        return cfg["score_exact"], "exact"
    if q_norm == alias_norm:
        return cfg["score_normalized_exact"], "exact"
    if q_stripped and q_stripped == alias_norm:
        return cfg["score_prefix_stripped_exact"], "distributor number"
    min_sub = cfg["min_substring_len"]
    best, kind = 0.0, ""
    for q in {q_norm, q_stripped} - {""}:
        if len(q) >= min_sub and q in alias_norm:
            s = cfg["score_scanned_in_name"] * (0.5 + 0.5 * len(q) / len(alias_norm))
            if s > best:
                best, kind = s, "scanned in name"
        if len(alias_norm) >= min_sub and alias_norm in q:
            s = cfg["score_name_in_scanned"] * (0.5 + 0.5 * len(alias_norm) / len(q))
            if s > best:
                best, kind = s, "name in scanned"
        if len(q) >= 5 and best < cfg["score_edit_distance"][0]:
            d = levenshtein(q, alias_norm, 3)
            if 1 <= d <= 3:
                s = cfg["score_edit_distance"][d - 1]
                if s > best:
                    best, kind = s, f"{d} character(s) differ"
        if best == 0:
            n = 0
            for x, y in zip(q, alias_norm):
                if x != y:
                    break
                n += 1
            if n >= cfg["score_common_prefix_min_len"]:
                best, kind = cfg["score_common_prefix"] * n / max(len(alias_norm), len(q)), "common prefix"
    return best, kind


def search(queries: list[str], limit: int | None = None) -> dict:
    """Return {"exact": [ids], "results": [{"component_id", "score", "match", "query"}]} best first."""
    cfg = settings.get("search")
    limit = limit or settings.get("scanner.search_result_limit", 10)
    exact_score = cfg["score_normalized_exact"]
    prepared = []
    for q in dict.fromkeys(clean(q) for q in queries if clean(q)):
        stripped = _DISTRIBUTOR_SUFFIX.sub("", _DISTRIBUTOR_PREFIX.sub("", q))
        prepared.append((q.upper(), norm_part(q), norm_part(stripped) if stripped != q else ""))
    per_component: dict[int, dict] = {}
    for cid, alias_upper, alias_norm in _cache.get():
        for q_upper, q_norm, q_stripped in prepared:
            s, kind = score_pair(q_upper, q_norm, q_stripped, alias_upper, alias_norm)
            if s <= 0:
                continue
            entry = per_component.setdefault(cid, {"component_id": cid, "score": 0.0, "match": "", "query": "", "hits": set()})
            entry["hits"].add(q_norm)
            if s > entry["score"]:
                entry.update(score=s, match=kind, query=q_upper)
    results = []
    for e in per_component.values():
        bonus = cfg["multi_hit_bonus"] * (len(e.pop("hits")) - 1)
        if e["score"] < exact_score:
            e["score"] = min(e["score"] + bonus, exact_score - 1)
        e["score"] = round(e["score"], 2)
        results.append(e)
    # equal scores: the hit from the longer scanned string first, strings without letters last
    results.sort(key=lambda e: (-e["score"], not re.search(r"[A-Z]", e["query"]), -len(e["query"]), e["component_id"]))
    exact = [e["component_id"] for e in results if e["score"] >= exact_score]
    return {"exact": exact, "results": results[:limit]}
