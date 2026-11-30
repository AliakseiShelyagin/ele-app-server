"""Document type registry - the extension point of the document database.

A new kind of document (e.g. "datasheets", "test reports") is added by writing one
DocumentType subclass and registering it; storage, tags, browsing, versioning, viewer
endpoints and component indexing come from the generic service/router for free.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..settings import settings
from .models import ParsedDocument
from .parsers.bom_parser import parse_bom
from .parsers.purchase_parser import parse_purchase


@dataclass(frozen=True)
class MetaField:
    key: str
    label: str


@dataclass
class DocumentType:
    type_id: str
    title: str
    parse: Callable[[Path], ParsedDocument]
    extensions_key: str                      # config key under "documents" with allowed extensions
    tag_kinds: tuple[str, ...]               # tag kinds a document of this type can carry
    required_any_tags: tuple[str, ...] = ()  # at least one tag from these kinds is required
    single_tags: tuple[str, ...] = ()        # tag kinds that allow only one tag per document
    versioned: bool = False                  # versions grouped into families by name
    meta_fields: tuple[MetaField, ...] = ()  # editable header fields shown in the viewer
    has_creator: bool = False
    # browse filters by a plain value (besides the project / PCB tags), e.g. the creator or the supplier;
    # the keys are columns known to service.VALUE_FILTERS
    value_filters: tuple[MetaField, ...] = ()
    default_sort: str = "date"               # see service.SORTS / META_DATE_SORTS
    columns: tuple[str, ...] = field(default=(
        "part_number", "manufacturer_part", "reference_designators", "supplier",
        "supplier_part", "price", "description", "quantity",
    ))

    @property
    def extensions(self) -> list[str]:
        return [e.lower() for e in settings.get(f"documents.{self.extensions_key}", [])]

    def manifest(self) -> dict:
        return {
            "type_id": self.type_id,
            "title": self.title,
            "extensions": self.extensions,
            "tag_kinds": list(self.tag_kinds),
            "required_any_tags": list(self.required_any_tags),
            "single_tags": list(self.single_tags),
            "versioned": self.versioned,
            "has_creator": self.has_creator,
            "meta_fields": [{"key": m.key, "label": m.label} for m in self.meta_fields],
            "value_filters": [{"key": m.key, "label": m.label} for m in self.value_filters],
            "default_sort": self.default_sort,
            "columns": list(self.columns),
        }


REGISTRY: dict[str, DocumentType] = {}


def register(doc_type: DocumentType) -> None:
    REGISTRY[doc_type.type_id] = doc_type


register(DocumentType(
    type_id="bom",
    title="BOM storage",
    parse=parse_bom,
    extensions_key="bom_extensions",
    tag_kinds=("project", "pcb"),
    required_any_tags=("project", "pcb"),
    single_tags=("pcb",),
    versioned=True,
))

register(DocumentType(
    type_id="purchase",
    title="Purchase lists",
    parse=parse_purchase,
    extensions_key="purchase_extensions",
    tag_kinds=("project", "pcb", "purchase"),
    has_creator=True,
    value_filters=(MetaField("creator", "Person"), MetaField("supplier", "Supplier")),
    default_sort="document_date",
    meta_fields=(
        MetaField("invoice_number", "Invoice / document no."),
        MetaField("order_number", "Order no."),
        MetaField("customer_number", "Customer no."),
        MetaField("sender", "Supplier (sender)"),
        MetaField("receiver", "Receiver"),
        MetaField("contact_name", "Contact"),
        MetaField("document_date", "Document date"),
        MetaField("order_date", "Order date"),
        MetaField("delivery_date", "Delivery date"),
        MetaField("currency", "Currency"),
    ),
    columns=("part_number", "manufacturer_part", "supplier_part", "description", "quantity", "price"),
))
