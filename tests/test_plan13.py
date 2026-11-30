"""Plan 13: more date formats, purchase lists sorted by document date by default, filters by person and supplier."""
import datetime as dt
import json

from src.documents import service
from src.documents.models import ParsedDocument
from src.documents.types import REGISTRY


def test_parse_date_more_formats():
    d = dt.date(2026, 11, 17)
    for s in ("17.11.2026 r.", "17 listopada 2026", "17 lis 2026", "Nov 17, 2026", "November 17th, 2026",
              "2026-11-17T10:00", "Data: 17/11/2026 12:30"):
        assert service.parse_date(s) == d, s
    assert service.parse_date("3 paź 2026") == dt.date(2026, 10, 3)
    for s in ("", "31.02.2026", "2026", "Nov 2026", "12345"):
        assert service.parse_date(s) is None, s


def _purchase(name, date="", creator="", sender="", tags=None):
    t = REGISTRY["purchase"]
    stored = service.store_file(t, f"{name}.pdf", b"%PDF")
    meta = {k: v for k, v in (("document_date", date), ("sender", sender)) if v}
    return service.create_document(t, filename=f"{name}.pdf", stored=stored, parsed=ParsedDocument(rows=[], meta=meta),
                                   name=name, version="", description="", creator=creator, tags=tags or {})


def test_manifest_has_value_filters_and_default_sort(client, auth_headers):
    types = {t["type_id"]: t for t in client.get("/api/docs/types", headers=auth_headers).json()}
    assert types["purchase"]["default_sort"] == "document_date"
    assert [f["key"] for f in types["purchase"]["value_filters"]] == ["creator", "supplier"]
    assert types["purchase"]["tag_kinds"][:2] == ["project", "pcb"]
    assert types["bom"]["value_filters"] == [] and types["bom"]["default_sort"] == "date"


def test_person_and_supplier_filters(client, auth_headers):
    names = {"V-a": ("01.02.2026", "Ann", "Mouser Electronics"), "V-b": ("05.02.2026", "ann ", "MOUSER  electronics"),
             "V-c": ("03.02.2026", "Bob", "TME"), "V-d": ("", "", "")}
    for n, (date, creator, sender) in names.items():
        _purchase(n, date, creator, sender)

    def browse(**query):
        docs = client.get("/api/docs/purchase", params=query, headers=auth_headers).json()
        return [d["name"] for d in docs if d["name"] in names]

    # no sort given: the type's default, document date, newest first
    assert browse() == ["V-b", "V-c", "V-a", "V-d"]
    assert browse(values=json.dumps({"creator": ["ANN"]})) == ["V-b", "V-a"]
    assert browse(values=json.dumps({"supplier": ["mouser electronics", "TME"], "creator": ["bob"]})) == ["V-c"]
    assert browse(values=json.dumps({"unknown": ["x"]})) == ["V-b", "V-c", "V-a", "V-d"]
    assert client.get("/api/docs/purchase", params={"values": "[1]"}, headers=auth_headers).status_code == 400

    opts = client.get("/api/docs/purchase/filter-values", headers=auth_headers).json()
    people = {o["value"].casefold(): o["count"] for o in opts["creator"]}
    assert people["ann"] == 2 and people["bob"] == 1 and "" not in people
    suppliers = {o["value"].casefold(): o["count"] for o in opts["supplier"]}
    assert suppliers["mouser electronics"] == 2 and suppliers["tme"] == 1
    assert client.get("/api/docs/bom/filter-values", headers=auth_headers).json() == {}


def test_summary_has_normalized_dates(client, auth_headers):
    _purchase("D-a", "27-MAR-26")
    _purchase("D-b", "someday")
    docs = {d["name"]: d for d in client.get("/api/docs/purchase", headers=auth_headers).json()}
    assert docs["D-a"]["dates"] == {"document_date": "2026-03-27"}
    assert docs["D-a"]["meta"]["document_date"] == "27-MAR-26"  # the text as on the document stays
    assert docs["D-b"]["dates"] == {}
    one = client.get(f"/api/docs/purchase/{docs['D-a']['id']}", headers=auth_headers).json()
    assert one["dates"] == {"document_date": "2026-03-27"}
