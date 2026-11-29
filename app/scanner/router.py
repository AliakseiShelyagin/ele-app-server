"""Scanner API. The client owns the scan loop and queue; the server decodes frames
(Python zxingcpp, see decode.py) and searches the component index."""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool

from ..auth import Session, require_session
from ..components.indexer import register_scanned
from ..settings import settings
from .decode import decode_image

router = APIRouter(prefix="/api/scanner", tags=["scanner"])


@router.post("/decode")
async def decode(image: UploadFile = File(...), crop_portrait: bool = Form(False),
                 _: Session = Depends(require_session)) -> dict:
    data = await image.read()
    if len(data) > settings.get("server.max_upload_mb", 50) * 1024 * 1024:
        raise HTTPException(413, "image too large")
    try:
        result = await run_in_threadpool(decode_image, data, crop_portrait)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    # A distributor label carrying a manufacturer part number we do not know yet is a
    # newly scanned component: add it to the index (plan 4, step 0).
    for label in result["labels"]:
        if label.get("mpn"):
            await run_in_threadpool(register_scanned, label["mpn"], label.get("manufacturer", ""))
    return result
