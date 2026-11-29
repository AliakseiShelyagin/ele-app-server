"""Online component data sources (plan 4, step 1 - deterministic search).

Only official distributor APIs are used; each needs its own free key in .env and is
skipped when the key is missing. A source result is accepted only when the returned
manufacturer part number equals the queried one (normalized) - a near miss is worse
than no data.

To add a source: write a class with `name` and `lookup(mpn) -> SourceResult | None`
and add it to `SOURCES`.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

import httpx

from ..settings import settings
from ..text_utils import clean, norm_part

log = logging.getLogger("indexer.sources")


@dataclass
class SourceResult:
    source: str
    mpn: str
    manufacturer: str = ""
    description: str = ""
    categories: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(default_factory=dict)
    datasheet_url: str = ""
    image_url: str = ""
    supplier_part: str = ""
    product_url: str = ""


def _client() -> httpx.Client:
    return httpx.Client(timeout=settings.get("indexer.request_timeout_s", 15),
                        headers={"User-Agent": settings.get("indexer.user_agent", "ele-toolkit-indexer")},
                        follow_redirects=True)


class MouserSource:
    name = "mouser"

    def enabled(self) -> bool:
        return bool(settings.get("indexer.sources.mouser.enabled") and settings.secret("MOUSER_API_KEY"))

    def lookup(self, mpn: str) -> SourceResult | None:
        url = settings.get("indexer.sources.mouser.url")
        body = {"SearchByPartRequest": {"mouserPartNumber": mpn, "partSearchOptions": "Exact"}}
        with _client() as c:
            r = c.post(url, params={"apiKey": settings.secret("MOUSER_API_KEY")}, json=body)
            r.raise_for_status()
            data = r.json()
        parts = (data.get("SearchResults") or {}).get("Parts") or []
        for p in parts:
            if norm_part(p.get("ManufacturerPartNumber", "")) != norm_part(mpn):
                continue
            attrs = {}
            for a in p.get("ProductAttributes") or []:
                k, v = clean(a.get("AttributeName")), clean(a.get("AttributeValue"))
                if k and v and k.lower() not in ("packaging", "standard pack qty"):
                    attrs[k] = v
            return SourceResult(
                source=self.name, mpn=p.get("ManufacturerPartNumber", mpn), manufacturer=clean(p.get("Manufacturer")),
                description=clean(p.get("Description")), categories=[clean(p.get("Category"))] if p.get("Category") else [],
                attributes=attrs, datasheet_url=clean(p.get("DataSheetUrl")), image_url=clean(p.get("ImagePath")),
                supplier_part=clean(p.get("MouserPartNumber")), product_url=clean(p.get("ProductDetailUrl")))
        return None


class DigiKeySource:
    name = "digikey"
    _token: tuple[str, float] = ("", 0.0)
    _lock = threading.Lock()

    def enabled(self) -> bool:
        return bool(settings.get("indexer.sources.digikey.enabled") and settings.secret("DIGIKEY_CLIENT_ID")
                    and settings.secret("DIGIKEY_CLIENT_SECRET"))

    def _access_token(self, c: httpx.Client) -> str:
        with self._lock:
            token, exp = DigiKeySource._token
            if token and exp > time.time() + 30:
                return token
            r = c.post(settings.get("indexer.sources.digikey.token_url"), data={
                "client_id": settings.secret("DIGIKEY_CLIENT_ID"),
                "client_secret": settings.secret("DIGIKEY_CLIENT_SECRET"),
                "grant_type": "client_credentials"})
            r.raise_for_status()
            d = r.json()
            DigiKeySource._token = (d["access_token"], time.time() + int(d.get("expires_in", 600)))
            return d["access_token"]

    def lookup(self, mpn: str) -> SourceResult | None:
        cfg = settings.get("indexer.sources.digikey")
        with _client() as c:
            headers = {
                "Authorization": f"Bearer {self._access_token(c)}",
                "X-DIGIKEY-Client-Id": settings.secret("DIGIKEY_CLIENT_ID"),
                "X-DIGIKEY-Locale-Site": cfg.get("locale_site", "PL"),
                "X-DIGIKEY-Locale-Language": cfg.get("locale_language", "en"),
                "X-DIGIKEY-Locale-Currency": cfg.get("locale_currency", "PLN"),
            }
            r = c.post(cfg["search_url"], headers=headers, json={"Keywords": mpn, "Limit": 5, "Offset": 0})
            r.raise_for_status()
            data = r.json()
        products = (data.get("ExactMatches") or []) + (data.get("Products") or [])
        for p in products:
            if norm_part(p.get("ManufacturerProductNumber", "")) != norm_part(mpn):
                continue
            desc = p.get("Description") or {}
            attrs = {clean(a.get("ParameterText")): clean(a.get("ValueText")) for a in p.get("Parameters") or []
                     if clean(a.get("ParameterText")) and clean(a.get("ValueText")) not in ("", "-")}
            cats = []
            cat = p.get("Category") or {}
            while cat:
                if cat.get("Name"):
                    cats.append(clean(cat["Name"]))
                children = cat.get("ChildCategories") or []
                cat = children[0] if children else None
            variations = p.get("ProductVariations") or []
            return SourceResult(
                source=self.name, mpn=p.get("ManufacturerProductNumber", mpn),
                manufacturer=clean((p.get("Manufacturer") or {}).get("Name")),
                description=clean(desc.get("DetailedDescription") or desc.get("ProductDescription")),
                categories=cats, attributes=attrs, datasheet_url=clean(p.get("DatasheetUrl")),
                image_url=clean(p.get("PhotoUrl")),
                supplier_part=clean(variations[0].get("DigiKeyProductNumber")) if variations else "",
                product_url=clean(p.get("ProductUrl")))
        return None


SOURCES = [MouserSource(), DigiKeySource()]


def lookup_all(mpn: str) -> tuple[list[SourceResult], list[str]]:
    """Query every enabled source. Returns (results, error messages)."""
    results, errors = [], []
    for src in SOURCES:
        if not src.enabled():
            continue
        try:
            res = src.lookup(mpn)
            if res:
                results.append(res)
        except Exception as exc:  # one broken source must not stop the others
            errors.append(f"{src.name}: {exc}")
            log.warning("source %s failed for %s: %s", src.name, mpn, exc)
        time.sleep(settings.get("indexer.delay_between_requests_s", 0.5))
    return results, errors


def download_image(url: str) -> bytes | None:
    if not url.startswith(("http://", "https://")):
        return None
    try:
        with _client() as c:
            r = c.get(url)
            r.raise_for_status()
            if not r.headers.get("content-type", "").startswith("image/") or len(r.content) > 5_000_000:
                return None
            return r.content
    except httpx.HTTPError as exc:
        log.info("image download failed %s: %s", url, exc)
        return None
