"""Parser output shared by all document types."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

ROW_FIELDS = (
    "part_number", "manufacturer_part", "reference_designators", "supplier",
    "supplier_part", "price", "description", "quantity",
)


@dataclass
class ParsedRow:
    part_number: str = ""
    manufacturer_part: str = ""
    reference_designators: str = ""
    supplier: str = ""
    supplier_part: str = ""
    price: str = ""
    description: str = ""
    quantity: int | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class ParsedDocument:
    rows: list[ParsedRow]
    meta: dict[str, str]
    warnings: list[str] = field(default_factory=list)
    suggested_tags: dict[str, list[str]] = field(default_factory=dict)  # kind -> names
