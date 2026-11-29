"""Parametric component search (plan 8): type -> parameter facets -> matching components.

Faceted search over components.params. For every parameter of the chosen type the response
lists only the values that still exist when all *other* parameter filters are applied, so the
client can update its choice lists in real time. A filter on one parameter is the union of
the ticked values and the typed text (substring match, spaces/case/µ ignored).

Values are grouped by a normalised key ("10 nF" == "10nF"); "Unknown" and nested values are
left out. Fine for the target size (hundreds to a few thousand components, in memory).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from .. import db
from . import extract

_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}
_NUM = re.compile(r"^[±+-]?\s*(\d+(?:[.,]\d+)?(?:/\d+)?)\s*([pnuµmkKMG]?)(.*)$")


def norm_key(key: str) -> str:
    return re.sub(r"[\s\-]+", "_", key.strip().lower())


def norm_value(value: str) -> str:
    text = re.sub(r"\s+", "", str(value)).lower()  # lower() also turns Ω into ω
    text = text.replace("µ", "u").replace("μ", "u").replace("ω", "ohm")
    return text.removeprefix("±").removeprefix("+/-")  # tolerance "10%" == "±10%"


_ACRONYMS = {"ic": "IC", "ldo": "LDO", "tvs": "TVS", "rf": "RF", "dc_dc": "DC-DC", "mcu": "MCU", "adc": "ADC",
             "dac": "DAC", "led": "LED", "mosfet": "MOSFET", "esr": "ESR", "i2c_address": "I2C address"}


def label(key: str) -> str:
    if key in _ACRONYMS:
        return _ACRONYMS[key]
    text = key.replace("_", " ")
    return text[:1].upper() + text[1:]


def _sort_key(display: str) -> tuple:
    """Numeric-aware: 100nF after 10nF, 1kΩ before 10kΩ; non-numbers alphabetically after."""
    m = _NUM.match(display.strip())
    if m:
        whole, _, den = m.group(1).replace(",", ".").partition("/")
        number = float(whole) / (float(den) or 1.0) if den else float(whole)  # "1/8W" = 0.125 W
        prefix, rest = m.group(2), m.group(3).strip()
        return (0, rest.lower(), number * _SI.get(prefix, 1.0), display)
    return (1, display.lower(), 0.0, display)


def _load(type_: str) -> tuple[Counter, list[dict]]:
    """(type counts over all components, components of the chosen type with flat params)."""
    types: Counter = Counter()
    comps = []
    with db.connection() as con:
        rows = con.execute("SELECT id, part_types, params FROM components").fetchall()
    for r in rows:
        t = db.loads(r["part_types"], [])
        types.update(dict.fromkeys(t, 1))
        if type_ and type_ not in t:
            continue
        flat = {}
        for k, v in db.loads(r["params"], {}).items():
            if isinstance(v, (dict, list)) or v in (None, ""):
                continue
            v = str(v).strip()
            if not v or v.lower() == extract.UNKNOWN.lower():
                continue
            flat[norm_key(k)] = (norm_value(v), v)
        comps.append({"id": r["id"], "params": flat})
    return types, comps


def search(type_: str, selected: dict[str, list[str]], text: dict[str, str], with_items: bool = False,
           limit: int = 200) -> dict:
    types, comps = _load(type_)
    selected = {norm_key(k): [str(v) for v in vs if str(v).strip()] for k, vs in selected.items()}
    sel = {k: {norm_value(v) for v in vs} for k, vs in selected.items()}
    txt = {norm_key(k): norm_value(v) for k, v in text.items() if str(v).strip()}
    active = {k for k in set(sel) | set(txt) if sel.get(k) or txt.get(k)}

    def match(c: dict, key: str) -> bool:
        pv = c["params"].get(key)
        if pv is None:
            return False
        return pv[0] in sel.get(key, ()) or (key in txt and txt[key] in pv[0])

    params_out = []
    consistent = True
    if type_:
        keys: Counter = Counter()
        for c in comps:
            keys.update(c["params"].keys())
        template = [norm_key(k) for k in extract.template_for([type_])]
        order = sorted(keys, key=lambda k: (k not in template, template.index(k) if k in template else 0, -keys[k], k))
        for key in dict.fromkeys(order + sorted(active)):
            others = [k for k in active if k != key]
            pool = [c for c in comps if all(match(c, k) for k in others)]
            values: dict[str, list] = defaultdict(lambda: [Counter(), 0])
            for c in pool:
                pv = c["params"].get(key)
                if pv:
                    values[pv[0]][0][pv[1]] += 1
                    values[pv[0]][1] += 1
            listed = [{"value": names.most_common(1)[0][0], "key": nk, "count": n} for nk, (names, n) in values.items()]
            listed.sort(key=lambda v: _sort_key(v["value"]))
            available = {v["key"] for v in listed}
            unavailable = [v for v in selected.get(key, []) if norm_value(v) not in available]  # as sent
            text_ok = key not in txt or any(txt[key] in v["key"] for v in listed)
            if unavailable or not text_ok:
                consistent = False
            params_out.append({"key": key, "label": label(key), "values": listed,
                               "unavailable": unavailable, "text_ok": text_ok, "active": key in active})
    matched = [c["id"] for c in comps if all(match(c, k) for k in active)] if type_ else []
    out = {
        "types": [{"type": t, "label": label(t), "count": n} for t, n in sorted(types.items(), key=lambda x: (-x[1], x[0]))],
        "type": type_, "params": params_out, "count": len(matched), "consistent": consistent,
    }
    if with_items:
        from .router import cards  # late import: router imports this module

        with db.connection() as con:
            info = cards(con, matched[:limit])
        out["items"] = sorted(info.values(), key=lambda c: c["part_number"].lower())
    return out
