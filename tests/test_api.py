import json
import time

import hashlib

from conftest import EXAMPLES, SU_HASH, SU_PASSWORD

from app import jobs
from app.agents import Agent, AgentUnavailable, parse_json
from app.auth import compute_mac, store

BOMS = EXAMPLES / "BOMs examples"


def su_login(client, headers, password):
    """What the app does: sha256 on the client, then an HMAC proof over a fresh nonce."""
    nonce = client.get("/api/auth/challenge").json()["nonce"]
    proof = compute_mac(hashlib.sha256(password.encode()).hexdigest(), nonce, "pytest")
    return client.post("/api/auth/superuser", headers=headers, json={"nonce": nonce, "proof": proof})


def upload_bom(client, headers, file="bom1.xlsx", tags=None, version="", name=""):
    with open(BOMS / file, "rb") as f:
        return client.post("/api/docs/bom", headers=headers,
                           files={"file": (file, f.read())},
                           data={"tags": json.dumps(tags if tags is not None else {"project": ["Rocket"], "pcb": ["Avionics"]}),
                                 "version": version, "name": name})


def test_health_is_public(client):
    assert client.get("/api/health").json()["ok"] is True


def test_handshake_rejects_wrong_mac_and_reused_nonce(client):
    nonce = client.get("/api/auth/challenge").json()["nonce"]
    bad = client.post("/api/auth/handshake", json={"client_id": "x", "nonce": nonce, "mac": "00"})
    assert bad.status_code == 401
    good_mac = compute_mac("test-client-key", nonce, "x")
    reused = client.post("/api/auth/handshake", json={"client_id": "x", "nonce": nonce, "mac": good_mac})
    assert reused.status_code == 401  # nonce was consumed by the failed attempt


def test_requires_token(client):
    assert client.get("/api/tags").status_code == 401
    assert client.get("/api/tags", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_tools_manifest(client, auth_headers):
    ids = [t["id"] for t in client.get("/api/tools", headers=auth_headers).json()]
    assert ids == ["bom_storage", "purchase_lists", "component_scanner", "component_index"]


def test_bom_upload_versions_browse_edit_delete(client, auth_headers):
    r = upload_bom(client, auth_headers, name="Avionics BOM")
    assert r.status_code == 200, r.text
    first = r.json()["id"]
    assert r.json()["rows"] == 55
    second = upload_bom(client, auth_headers, "bom3.xml", version="v2.0", name="Avionics BOM").json()["id"]

    rows = client.get("/api/docs/bom", headers=auth_headers).json()
    entry = next(d for d in rows if d["name"] == "Avionics BOM")
    assert entry["id"] == second  # only the latest version is listed
    assert [v["version"] for v in entry["versions"]] == ["v2.0", "v1.0"]
    assert {t["name"] for t in entry["tags"]} >= {"Rocket", "Avionics", "v2.0"}

    pcb_id = next(t["id"] for t in entry["tags"] if t["kind"] == "pcb")
    assert client.get(f"/api/docs/bom?pcb={pcb_id}", headers=auth_headers).json()
    assert client.get("/api/docs/bom?q=Avionics", headers=auth_headers).json()
    assert client.get("/api/docs/bom?q=nothing-like-this", headers=auth_headers).json() == []

    view = client.get(f"/api/docs/bom/{first}", headers=auth_headers).json()
    assert view["version"] == "v1.0" and len(view["rows"]) == 55

    patched = client.patch(f"/api/docs/bom/{first}", headers=auth_headers,
                           json={"name": "Avionics main BOM", "tags": {"project": ["Rocket", "Balloon"], "pcb": []}}).json()
    assert patched["name"] == "Avionics main BOM"
    assert {t["name"] for t in patched["tags"] if t["kind"] == "project"} == {"Rocket", "Balloon"}
    assert client.get(f"/api/docs/bom/{second}", headers=auth_headers).json()["name"] == "Avionics main BOM"

    assert client.patch(f"/api/docs/bom/{first}", headers=auth_headers, json={"tags": {}}).status_code == 400
    assert client.delete(f"/api/docs/bom/{second}", headers=auth_headers).json()["ok"]
    entry = next(d for d in client.get("/api/docs/bom", headers=auth_headers).json() if d["name"] == "Avionics main BOM")
    assert entry["id"] == first  # previous version is the latest again


def test_bom_upload_validation(client, auth_headers):
    r = upload_bom(client, auth_headers, tags={})
    assert r.status_code == 400
    r = client.post("/api/docs/bom", headers=auth_headers, files={"file": ("a.pdf", b"%PDF")},
                    data={"tags": json.dumps({"project": ["P"]})})
    assert r.status_code == 400


def test_purchase_upload_and_indexing_links(client, auth_headers):
    with open(EXAMPLES / "Purchase lists" / "Faktura1.pdf", "rb") as f:
        r = client.post("/api/docs/purchase", headers=auth_headers, files={"file": ("Faktura1.pdf", f.read())},
                        data={"creator": "Jan", "tags": "{}"})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    doc = client.get(f"/api/docs/purchase/{doc_id}", headers=auth_headers).json()
    assert doc["meta"]["invoice_number"] == "F/2026/89545"
    assert any(t["kind"] == "purchase" and t["name"] == "F/2026/89545" for t in doc["tags"])
    edited = client.patch(f"/api/docs/purchase/{doc_id}", headers=auth_headers,
                          json={"meta": {"receiver": "AGH Space Systems"}}).json()
    assert edited["meta"]["receiver"] == "AGH Space Systems"

    upload_bom(client, auth_headers, name="Indexed BOM")
    jobs.run_pending_now()

    res = client.post("/api/components/search", headers=auth_headers, json={"queries": ["LT3092ETS8#TRPBF"]}).json()
    comp = res["exact"]
    assert comp and comp["part_number"] == "LT3092ETS8#TRPBF"
    assert "current_source" in comp["part_types"]
    assert any(p["identifier"] == "F/2026/89545" for p in comp["usage"]["purchases"])
    assert any(p["name"] == "Avionics" for p in comp["usage"]["pcbs"])
    assert any(a["alias"] == "1210458" and a["kind"] == "supplier" for a in comp["aliases"])

    lst = client.get("/api/components?q=GRM", headers=auth_headers).json()
    assert lst["total"] >= 1
    full = client.get(f"/api/components/{lst['items'][0]['id']}", headers=auth_headers).json()
    assert full["params"]  # template keys, "Unknown" where not found

    # generic library names never become components
    assert client.get("/api/components?q=RES-2", headers=auth_headers).json()["total"] == 0


def test_search_scoring(client, auth_headers):
    def top(queries):
        return client.post("/api/components/search", headers=auth_headers, json={"queries": queries}).json()

    r = top(["stm32f446vet6"])
    assert r["exact"]["part_number"] == "STM32F446VET6"
    r = top(["595-STM32F446VET6"])  # distributor prefix -> very high, but not "exact"
    assert r["exact"] is None and r["results"][0]["component"]["part_number"] == "STM32F446VET6"
    r = top(["STM32F446VET7"])  # one character off
    assert r["exact"] is None and r["results"][0]["component"]["part_number"] == "STM32F446VET6"
    r = top(["STM32F446"])  # scanned is part of the name
    assert r["results"][0]["component"]["part_number"] == "STM32F446VET6"
    r = top(["zzzzzz"])
    assert r["results"] == []


def test_scanner_decode_endpoint(client, auth_headers):
    data = (EXAMPLES / "scanner" / "1.jpg").read_bytes()
    r = client.post("/api/scanner/decode", headers=auth_headers, files={"image": ("f.jpg", data, "image/jpeg")})
    assert r.status_code == 200
    assert "TPS2553DBVR-1" in r.json()["candidates"]


def test_tags_and_superuser(client, auth_headers):
    t = client.post("/api/tags", headers=auth_headers, json={"kind": "project", "name": "Temp"}).json()
    assert client.post("/api/tags", headers=auth_headers, json={"kind": "project", "name": "temp"}).json()["id"] == t["id"]
    assert client.patch(f"/api/tags/{t['id']}", headers=auth_headers, json={"name": "Temporary"}).json()["name"] == "Temporary"
    assert client.delete(f"/api/tags/{t['id']}", headers=auth_headers).status_code == 403
    assert client.get("/api/admin/config", headers=auth_headers).status_code == 403

    assert su_login(client, auth_headers, "wrong").status_code == 401
    nonce = client.get("/api/auth/challenge").json()["nonce"]
    raw = client.post("/api/auth/superuser", headers=auth_headers, json={"nonce": nonce, "proof": SU_HASH})
    assert raw.status_code == 401  # sending the bare hash is not accepted
    r = su_login(client, auth_headers, SU_PASSWORD)
    assert r.status_code == 200 and r.json()["expires_in"] == 3600
    assert client.post("/api/auth/ping", headers=auth_headers).json()["superuser"] is True

    assert client.delete(f"/api/tags/{t['id']}", headers=auth_headers).json()["ok"]
    cfg = client.get("/api/admin/config", headers=auth_headers).json()
    cfg["search"]["multi_hit_bonus"] = 4
    assert client.put("/api/admin/config", headers=auth_headers, json=cfg).json()["ok"]
    assert client.get("/api/admin/config", headers=auth_headers).json()["search"]["multi_hit_bonus"] == 4
    assert client.put("/api/admin/config", headers=auth_headers, json={"server": {}}).status_code == 400
    cfg["auth"]["note"] = SU_HASH  # secrets must never be stored in config.json
    assert client.put("/api/admin/config", headers=auth_headers, json=cfg).status_code == 400
    assert client.get("/api/admin/logs?lines=20", headers=auth_headers).json()["lines"]
    hist = client.get("/api/admin/jobs", headers=auth_headers).json()
    assert hist["stats"].get("done", 0) >= 1
    assert client.get("/api/admin/status", headers=auth_headers).json()["agents_available"] is False

    # idle client -> elevation dropped ("connection ended")
    session = store.get(auth_headers["Authorization"][7:])
    session.last_seen = time.time() - 10_000
    assert client.post("/api/auth/ping", headers=auth_headers).json()["superuser"] is False
    assert client.post("/api/auth/superuser/logout", headers=auth_headers).json()["superuser"] is False


def test_agent_module_is_standalone():
    assert parse_json('```json\n{"types": ["resistor"]}\n```') == {"types": ["resistor"]}
    assert parse_json('Sure: {"a": 1}') == {"a": 1}
    try:
        Agent("component_classifier").json("s", "u")
        raise AssertionError("expected AgentUnavailable")
    except AgentUnavailable:
        pass


def test_bom_auto_version_by_pcb(client, auth_headers):
    tags = {"project": ["Versioning"], "pcb": ["PowerBoard"]}
    a = upload_bom(client, auth_headers, tags=tags, name="power_rev_a").json()["id"]
    b = upload_bom(client, auth_headers, "bom3.xml", tags=tags, name="power_rev_b").json()["id"]
    c = upload_bom(client, auth_headers, tags=tags, version="v3.0", name="power_rev_c").json()["id"]
    d = upload_bom(client, auth_headers, "bom3.xml", tags=tags, name="power_rev_d").json()["id"]
    versions = {i: client.get(f"/api/docs/bom/{i}", headers=auth_headers).json()["version"] for i in (a, b, c, d)}
    assert versions == {a: "v1.0", b: "v1.1", c: "v3.0", d: "v3.1"}
    pcb = [x for x in client.get("/api/docs/bom?q=PowerBoard", headers=auth_headers).json()]
    assert len(pcb) == 1 and pcb[0]["id"] == d  # one family for the PCB, latest version shown
    assert [v["version"] for v in pcb[0]["versions"]] == ["v3.1", "v3.0", "v1.1", "v1.0"]


def test_manual_component_and_icons(client, auth_headers):
    r = client.post("/api/components", headers=auth_headers,
                    json={"part_number": "ERJ-3EKF1001V", "description": "Chip resistor 1k 1% 0603 0.1W"})
    assert r.status_code == 200 and r.json()["created"]
    cid = r.json()["id"]
    again = client.post("/api/components", headers=auth_headers, json={"part_number": "erj3ekf1001v"}).json()
    assert again == {"id": cid, "created": False}
    assert client.post("/api/components", headers=auth_headers, json={"part_number": " "}).status_code == 400
    jobs.run_pending_now()
    c = client.get(f"/api/components/{cid}", headers=auth_headers).json()
    assert c["part_types"][0] == "resistor" and c["icon"] == "resistor"
    assert c["params"]["resistance"] == "1kΩ" and c["params"]["package"] == "0603"
    # every component has an icon, also without any online source
    items = client.get("/api/components?limit=200", headers=auth_headers).json()["items"]
    assert items and all(i["icon"] for i in items)


def test_agent_prompts_come_from_config():
    from app.components.indexer import _prompt

    text = _prompt("component_summarizer", keys="resistance, package")
    assert "resistance, package" in text and "$keys" not in text
    assert "$types" not in _prompt("component_classifier", types="resistor")


def test_original_file_download(client, auth_headers):
    original = (BOMS / "bom1.xlsx").read_bytes()
    doc_id = upload_bom(client, auth_headers, tags={"pcb": ["DownloadTest"]}).json()["id"]
    r = client.get(f"/api/docs/bom/{doc_id}/file", headers=auth_headers)
    assert r.status_code == 200 and r.content == original
    assert "bom1.xlsx" in r.headers.get("content-disposition", "")
    assert client.get(f"/api/docs/bom/{doc_id}/file").status_code == 401
