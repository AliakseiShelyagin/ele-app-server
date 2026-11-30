"""Plan 12: project tags on purchase lists, sorting purchase lists by document date."""
import datetime as dt

from src.documents import service
from src.documents.models import ParsedDocument
from src.documents.types import REGISTRY


def test_parse_date():
    d = dt.date(2026, 3, 27)
    for s in ("2026-03-27", "27.03.2026", "27-03-2026", "27/03/26", "27-MAR-26", "27 March 2026", " 27.3.2026 "):
        assert service.parse_date(s) == d, s
    for s in ("", "soon", "31.02.2026", "2026"):
        assert service.parse_date(s) is None, s


def _purchase(name, date, tags=None):
    t = REGISTRY["purchase"]
    stored = service.store_file(t, f"{name}.pdf", b"%PDF")
    meta = {"document_date": date} if date else {}
    return service.create_document(t, filename=f"{name}.pdf", stored=stored, parsed=ParsedDocument(rows=[], meta=meta),
                                   name=name, version="", description="", creator="", tags=tags or {})


def test_purchase_sort_by_document_date_and_project_tag(client, auth_headers):
    assert "project" in REGISTRY["purchase"].tag_kinds
    ids = {n: _purchase(n, d) for n, d in (("P-mid", "17.11.2026"), ("P-old", "27-MAR-26"), ("P-none", ""),
                                           ("P-new", "2026-12-01"))}
    _purchase("P-tagged", "01.01.2025", {"project": ["Rover-12"]})

    def names(order):
        docs = client.get(f"/api/docs/purchase?sort=document_date&order={order}", headers=auth_headers).json()
        return [d["name"] for d in docs if d["name"] in ids]

    assert names("desc") == ["P-new", "P-mid", "P-old", "P-none"]  # no date: last in both orders
    assert names("asc") == ["P-old", "P-mid", "P-new", "P-none"]

    proj = [t for t in client.get("/api/tags?kind=project", headers=auth_headers).json() if t["name"] == "Rover-12"]
    docs = client.get(f"/api/docs/purchase?project={proj[0]['id']}", headers=auth_headers).json()
    assert [d["name"] for d in docs] == ["P-tagged"]
