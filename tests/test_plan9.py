"""Plan 9: component tags, barcode positions; plan 12: no photo download."""
import cv2
import numpy as np
import zxingcpp

from src import agents, jobs
from src.components import indexer
from src.scanner.decode import decode_image


def test_component_tags(client, auth_headers):
    cid = client.post("/api/components", headers=auth_headers, json={"part_number": "TAGTEST-01"}).json()["id"]
    r = client.put(f"/api/components/{cid}/tags", headers=auth_headers,
                   json={"tags": {"project": ["Rover", "Rover"], "pcb": ["Motor driver"]}})
    assert r.status_code == 200, r.text
    assert sorted((t["kind"], t["name"]) for t in r.json()["tags"]) == [("pcb", "Motor driver"), ("project", "Rover")]
    # replacing one kind keeps the other
    r = client.put(f"/api/components/{cid}/tags", headers=auth_headers, json={"tags": {"project": []}}).json()
    assert [(t["kind"], t["name"]) for t in r["tags"]] == [("pcb", "Motor driver")]
    assert client.put(f"/api/components/{cid}/tags", headers=auth_headers,
                      json={"tags": {"version": ["v1"]}}).status_code == 400
    # the index search finds components by their tags; the tag list counts the usage
    items = client.get("/api/components?q=Motor driver", headers=auth_headers).json()["items"]
    assert cid in [i["id"] for i in items]
    pcb = [t for t in client.get("/api/tags?kind=pcb", headers=auth_headers).json() if t["name"] == "Motor driver"]
    assert pcb[0]["usage"] == 1


def test_no_photo_download(client, auth_headers, monkeypatch):
    """Plan 12: indexing never searches for or downloads component photos."""
    def fake_json(self, system, user):
        assert self.profile_name != "image_finder"
        raise agents.AgentError("no agents in this test")

    monkeypatch.setattr(agents, "available", lambda: True)
    monkeypatch.setattr(agents.Agent, "json", fake_json)
    cid = client.post("/api/components", headers=auth_headers,
                      json={"part_number": "RC0603FR-0710KL", "description": "RES 10K 1% 0603"}).json()["id"]
    jobs.run_pending_now()
    c = client.get(f"/api/components/{cid}", headers=auth_headers).json()
    assert "has_image" not in c and c["icon"]
    assert client.get(f"/api/components/{cid}/image", headers=auth_headers).status_code in (404, 405)
    assert not hasattr(indexer, "fetch_image")


def test_decoded_codes_have_positions():
    img = np.full((600, 800), 255, np.uint8)
    code = zxingcpp.create_barcode("POSTEST123", zxingcpp.BarcodeFormat.Code128)
    bar = np.array(zxingcpp.write_barcode_to_image(code, scale=3))
    bar = cv2.resize(bar, (400, 120), interpolation=cv2.INTER_NEAREST)
    img[400:520, 300:700] = bar  # lower right part of the frame
    ok, buf = cv2.imencode(".png", img)
    res = decode_image(buf.tobytes())
    c = next(c for c in res["codes"] if c["text"] == "POSTEST123")
    xs, ys = [p[0] for p in c["points"]], [p[1] for p in c["points"]]
    assert 0.3 < min(xs) < max(xs) < 0.9 and 0.6 < min(ys) < max(ys) < 0.9
