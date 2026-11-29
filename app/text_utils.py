"""Small string helpers shared by parsers, indexer and search."""
from __future__ import annotations

import re
import unicodedata

_NORM_DROP = re.compile(r"[\s\-_./#,()+]")


def clean(value: object) -> str:
    """Cell value -> trimmed single-line string ('' for None/NaN)."""
    if value is None:
        return ""
    if isinstance(value, float):
        if value != value:  # NaN
            return ""
        if value.is_integer():
            value = int(value)
    text = str(value).replace(" ", " ")
    return re.sub(r"\s+", " ", text).strip()


def norm_header(value: object) -> str:
    text = unicodedata.normalize("NFKD", clean(value).lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("ł", "l")
    return re.sub(r"[^a-z0-9#]+", " ", text).strip()


def norm_part(value: str) -> str:
    """Normalized part-number key: upper case, punctuation and spaces removed."""
    return _NORM_DROP.sub("", clean(value).upper())


def parse_int(value: object) -> int | None:
    text = clean(value).replace(" ", "")
    if not text:
        return None
    m = re.match(r"^-?\d+(?:[.,]0+)?$", text)
    if m:
        return int(re.split(r"[.,]", text)[0])
    m = re.match(r"^(\d+)", text)
    return int(m.group(1)) if m else None


def is_readable(text: str) -> bool:
    return bool(text) and all(ch.isprintable() for ch in text)
