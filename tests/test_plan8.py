"""Plan 8: single PCB tag, parametric search, live lookup for the scanner."""
import json
import time

from test_api import BOMS

from app import jobs
from app.components import live, parametric


def _add(client, headers, pn, desc):
    r = client.post("/api/components", headers=headers, json={"part_number": pn, "description": desc})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_bom_keeps_only_one_pcb_tag(client, auth_headers):
    types = {t["type_id"]: t for t in client.get("/api/docs/types", headers=auth_headers).json()}
    assert types["bom"]["single_tags"] == ["pcb"] and types["purchase"]["single_tags"] == []
    with open(BOMS / "bom1.xlsx", "rb") as f:
        r = client.post("/api/docs/bom", headers=auth_headers, files={"file": ("bom1.xlsx", f.read())},
                        data={"tags": json.dumps({"pcb": ["SingleA", "SingleB"]}), "name": "single"})
    doc = client.get(f"/api/docs/bom/{r.json()['id']}", headers=auth_headers).json()
    assert [t["name"] for t in doc["tags"] if t["kind"] == "pcb"] == ["SingleA"]


def test_parametric_facets(client, auth_headers):
    ids = [
        _add(client, auth_headers, "PTEST-C1", "CAP CER 100nF 50V X7R 0603"),
        _add(client, auth_headers, "PTEST-C2", "CAP CER 100nF 16V X7R 0402"),
        _add(client, auth_headers, "PTEST-C3", "CAP CER 10uF 16V X5R 0805"),
    ]
    jobs.run_pending_now()
    url = "/api/components/parametric"
    base = client.post(url, headers=auth_headers, json={}).json()
    assert any(t["type"] == "capacitor" for t in base["types"]) and base["params"] == []

    r = client.post(url, headers=auth_headers, json={"type": "capacitor"}).json()
    keys = [p["key"] for p in r["params"]]
    assert keys[:2] == ["capacitance", "voltage_rating"]  # template order first
    cap = next(p for p in r["params"] if p["key"] == "capacitance")
    values = [v["value"] for v in cap["values"]]
    assert values.index("100nF") < values.index("10uF")  # numeric order, not alphabetical

    # 100nF selected: the voltage list only offers what exists together with 100nF
    r = client.post(url, headers=auth_headers, json={"type": "capacitor", "selected": {"capacitance": ["100nF"]},
                                                      "items": True}).json()
    volt = next(p for p in r["params"] if p["key"] == "voltage_rating")
    assert {"50V", "16V"} <= {v["value"] for v in volt["values"]}
    assert r["consistent"] and r["count"] >= 2
    assert {ids[0], ids[1]} <= {c["id"] for c in r["items"]} and ids[2] not in {c["id"] for c in r["items"]}
    # the capacitance list itself is not narrowed by its own filter
    cap = next(p for p in r["params"] if p["key"] == "capacitance")
    assert "10uF" in {v["value"] for v in cap["values"]}

    # 10uF + 50V never occur together -> inconsistent, 0 results
    r = client.post(url, headers=auth_headers, json={
        "type": "capacitor", "selected": {"capacitance": ["10uF"], "voltage_rating": ["50V"]}}).json()
    assert not r["consistent"] and r["count"] == 0
    volt = next(p for p in r["params"] if p["key"] == "voltage_rating")
    assert volt["unavailable"] == ["50V"]
    # typed text matches by substring, ignoring spaces and case
    r = client.post(url, headers=auth_headers, json={"type": "capacitor", "text": {"capacitance": "100 NF"}}).json()
    assert r["consistent"] and r["count"] >= 2
    r = client.post(url, headers=auth_headers, json={"type": "capacitor", "text": {"capacitance": "zzz"}}).json()
    assert not r["consistent"] and r["count"] == 0


def test_live_lookup_ranking_and_heuristic():
    assert live.rank(["12345678", "LM317", "GRM155R71C104KA88D", "lm317"]) == [
        "GRM155R71C104KA88D", "LM317", "12345678"]
    assert live.looks_like_part("GRM155R71C104KA88D")
    assert not live.looks_like_part("12345678")
    assert not live.looks_like_part("https://example.com/x1")
    assert not live.looks_like_part("RES-2")
    assert not live.looks_like_part("LOT12") and not live.looks_like_part("QTY: 100")
    assert live.looks_like_part("SN74HC00N")
    found = live.detect(["20240115", "595-TPS62130RGTR", "QTY 100"])
    assert [c["part_number"] for c in found] == ["TPS62130RGTR"]


def test_live_lookup_preview_and_add(client, auth_headers):
    r = client.post("/api/components/lookup", headers=auth_headers,
                    json={"queries": ["LOT12", "CRCW060310K0FKEA", "99887766"]}).json()
    cands = r["candidates"]
    assert [c["part_number"] for c in cands] == ["CRCW060310K0FKEA"]
    c = cands[0]
    assert c["id"] == 0 and not c["in_index"] and c["status"] == "pending"
    for _ in range(100):  # details are filled in the background
        p = client.get(f"/api/components/lookup/{c['preview_id']}", headers=auth_headers).json()
        if p["status"] not in ("pending", "indexing"):
            break
        time.sleep(0.05)
    assert p["status"] not in ("pending", "indexing")
    assert p["icon"] and "_analysis" not in p
    # not in the index until "+" is pressed
    assert client.post("/api/components/search", headers=auth_headers,
                       json={"queries": ["CRCW060310K0FKEA"]}).json()["exact"] is None
    cid = client.post(f"/api/components/lookup/{c['preview_id']}/add", headers=auth_headers).json()["id"]
    comp = client.get(f"/api/components/{cid}", headers=auth_headers).json()
    assert comp["part_number"] == "CRCW060310K0FKEA" and comp["status"] == p["status"]
    # a second lookup knows it is in the index now
    again = client.post("/api/components/lookup", headers=auth_headers, json={"queries": ["CRCW060310K0FKEA"]}).json()
    assert again["candidates"][0]["in_index"] and again["candidates"][0]["id"] == cid
    assert client.get("/api/components/lookup/nope", headers=auth_headers).status_code == 404


def test_parametric_value_helpers():
    assert parametric.norm_value("10 kΩ") == parametric.norm_value("10kohm")
    assert parametric.norm_key("Temperature range") == parametric.norm_key("temperature_range")
