"""Barcode decoding for the component scanner (plan 5).

Pipeline (based on docs/research/scanner/test.py):
  1. grayscale, optional centre crop to a 3:4 portrait rectangle, downscale large frames
  2. contrast boost, zxingcpp over the whole frame          ("trivial method")
  3. Sobel-x gradient -> blur -> Otsu -> contours; every wide rectangle is deskewed and
     decoded separately                                     ("preprocessing method")
  4. step 3 again on the frame rotated by 90 deg, so vertical 1D codes are found too
All pixel constants of test.py are expressed as fractions of the frame size.

Then the useful strings are kept (filters from the plan) and ECIA / ANSI MH10.8.2
2D labels ("[)>" Data Matrix on distributor bags) are split into their fields.
"""
from __future__ import annotations

import re

import cv2
import numpy as np
import zxingcpp

from ..settings import settings

GS, RS, EOT = "\x1d", "\x1e", "\x04"
# zxing-cpp's human-readable text shows control characters as Unicode control pictures
_PICTURES = {"␝": GS, "␞": RS, "␄": EOT, "␠": " "}

# ANSI MH10.8.2 data identifiers that appear on component labels (longest first)
ECIA_FIELDS = {
    "30P": "alt_part", "1P": "mpn", "P": "customer_part", "14K": "line", "11K": "invoice", "1K": "order",
    "K": "customer_po", "Q": "quantity", "1V": "manufacturer", "4L": "country", "1T": "lot",
    "9D": "date_code", "10D": "date_code", "11Z": "ext1", "12Z": "ext2", "13Z": "ext3", "20Z": "ext4",
}
_ECIA_RE = re.compile("^(" + "|".join(sorted(ECIA_FIELDS, key=len, reverse=True)) + ")(.*)$", re.S)


def _cfg(key: str):
    return settings.get(f"scanner.{key}")


def _crop_horizontal_rect(img: np.ndarray, box: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Deskewed crop of a rotated rectangle and the matrix mapping crop pixels back to img pixels."""
    pts = np.asarray(box, np.float32).reshape(4, 2)
    pts = pts[np.argsort(pts[:, 0])]
    left = pts[:2][np.argsort(pts[:2, 1])]
    right = pts[2:][np.argsort(pts[2:, 1])]
    src = np.array([left[0], right[0], right[1], left[1]], np.float32)
    w = max(1, round((np.linalg.norm(src[1] - src[0]) + np.linalg.norm(src[2] - src[3])) / 2))
    h = max(1, round((np.linalg.norm(src[3] - src[0]) + np.linalg.norm(src[2] - src[1])) / 2))
    dst = np.float32([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]])
    m = cv2.getPerspectiveTransform(src, dst)
    return cv2.warpPerspective(img, m, (w, h)), np.linalg.inv(m)


def prepare(image: np.ndarray, crop_portrait: bool) -> np.ndarray:
    if image.ndim == 3:
        image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if crop_portrait:  # centre 3:4 vertical rectangle, as shown in the mobile preview
        h, w = image.shape
        ratio = _cfg("crop_portrait_ratio")  # width / height
        if w / h > ratio:
            nw = int(h * ratio)
            x = (w - nw) // 2
            image = image[:, x:x + nw]
        else:
            nh = int(w / ratio)
            y = (h - nh) // 2
            image = image[y:y + nh, :]
    max_side = _cfg("max_side_px")
    h, w = image.shape
    if max(h, w) > max_side:
        scale = max_side / max(h, w)
        image = cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    return image


def _regions(gray: np.ndarray, contrast: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    h, w = gray.shape
    side = max(h, w)
    k = max(3, int(round(side * _cfg("blur_kernel_frac"))))
    min_area = h * w * _cfg("min_contour_area_frac")
    pad = max(2, side * _cfg("crop_pad_frac"))
    grad = cv2.convertScaleAbs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=-1))
    blur = cv2.blur(grad, (k, k))
    _, binary = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    crops = []
    for contour in contours:
        if cv2.contourArea(contour) < min_area:
            continue
        (cx, cy), (rw, rh), angle = cv2.minAreaRect(contour)
        if min(rw, rh) == 0:
            continue
        box = cv2.boxPoints(((cx, cy), (rw + 2 * pad, rh + 2 * pad), angle)).astype(np.int32)
        _, _, bw, bh = cv2.boundingRect(box)
        if bw < bh * _cfg("min_aspect"):
            continue
        crops.append(_crop_horizontal_rect(contrast, box))
    return crops


def _points(b) -> np.ndarray:
    p = b.position
    return np.float32([[q.x, q.y] for q in (p.top_left, p.top_right, p.bottom_right, p.bottom_left)])


def _to_frame(pts: np.ndarray, back: np.ndarray) -> np.ndarray:
    """Apply a 3x3 matrix (crop -> frame) to Nx2 points."""
    return cv2.perspectiveTransform(pts.reshape(-1, 1, 2), back).reshape(-1, 2)


def read_codes(gray: np.ndarray) -> list[dict]:
    """Decoded codes with their corner points, normalised to the frame (0..1, x right, y down),
    so the app can highlight them on the camera preview."""
    h, w = gray.shape
    contrast = cv2.convertScaleAbs(gray, alpha=_cfg("contrast_alpha"), beta=_cfg("contrast_beta"))
    found: dict[str, dict] = {}

    def add(results, back: np.ndarray, rotated: bool) -> None:
        for b in results:
            text = b.text
            if not text or text in found:
                continue
            pts = _to_frame(_points(b), back)
            if rotated:  # frame rotated 90 deg clockwise: (x', y') -> (y', h - 1 - x')
                pts = np.stack([pts[:, 1], h - 1 - pts[:, 0]], axis=1)
            norm = [[round(float(x) / w, 4), round(float(y) / h, 4)] for x, y in pts]
            found[text] = {"text": text, "format": str(b.format).split(".")[-1], "points": norm}

    add(zxingcpp.read_barcodes(contrast), np.eye(3), False)
    up = _cfg("crop_upscale")
    for rotated, (g, c) in enumerate(((gray, contrast),
                                      (cv2.rotate(gray, cv2.ROTATE_90_CLOCKWISE), cv2.rotate(contrast, cv2.ROTATE_90_CLOCKWISE)))):
        for crop, back in _regions(g, c):
            res = zxingcpp.read_barcodes(crop)
            scale = np.eye(3)
            if not res and up > 1:  # thin / skewed codes decode after upscaling
                res = zxingcpp.read_barcodes(cv2.resize(crop, None, fx=up, fy=up, interpolation=cv2.INTER_CUBIC))
                scale = np.diag([1 / up, 1 / up, 1.0])
            add(res, back @ scale, bool(rotated))
    return list(found.values())


def parse_ecia(text: str) -> dict[str, str] | None:
    t = "".join(_PICTURES.get(ch, ch) for ch in text)
    if not t.startswith("[)>"):
        return None
    body = t[3:].strip(RS + EOT)
    fields: dict[str, str] = {}
    for chunk in re.split(f"[{GS}{RS}]", body):
        chunk = chunk.strip(EOT)
        if not chunk or chunk in ("06", "05"):
            continue
        m = _ECIA_RE.match(chunk)
        if m:
            fields.setdefault(ECIA_FIELDS[m.group(1)], m.group(2).strip())
    return fields or None


def useful(text: str) -> bool:
    """Plan filters: no small numbers, no unreadable characters, at least 5 characters."""
    t = text.strip()
    if len(t) < _cfg("filter_min_length"):
        return False
    if not all(ch.isprintable() for ch in t):
        return False
    if t.isdigit() and int(t) < _cfg("filter_min_number"):
        return False
    return True


def decode_image(data: bytes, crop_portrait: bool = False) -> dict:
    arr = np.frombuffer(data, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise ValueError("not an image")
    gray = prepare(img, crop_portrait)
    codes = read_codes(gray)
    candidates: list[str] = []
    labels: list[dict] = []
    for c in codes:
        ecia = parse_ecia(c["text"])
        if ecia:
            labels.append(ecia)
            for key in ("mpn", "customer_part", "alt_part"):
                v = ecia.get(key, "")
                if v and useful(v) and v not in candidates:
                    candidates.append(v)
            continue
        if useful(c["text"]) and c["text"].strip() not in candidates:
            candidates.append(c["text"].strip())
    return {"codes": codes, "candidates": candidates, "labels": labels, "size": list(gray.shape[::-1])}
