"""Image endpoint for picture questions — the only upload in the product.

Images live for the duration of one question. They are validated, handed to the
Pi runtime (which keeps them inside the conversation's 7-day session), and the
temporary file is deleted immediately after hand-off.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, UploadFile
from fastapi.responses import JSONResponse

from ..deps import current_user, state_of
from ..errors import ApiError
from ..services.users import User

router = APIRouter(prefix="/api/media", tags=["media"])


@router.post("")
async def upload_image(request: Request, file: UploadFile, user: User = Depends(current_user)) -> JSONResponse:
    state = state_of(request)
    limit = state.settings.max_image_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise ApiError("file_too_large", f"图片不能超过 {state.settings.max_image_mb} MB", 413)
    upload = state.uploads.save(user.id, file.filename or "image", data)
    state.audit.record("media.upload", user_id=user.id, detail={"bytes": upload.size, "mime": upload.mime})
    return JSONResponse(
        {
            "image_id": upload.id,
            "mime": upload.mime,
            "size": upload.size,
            "expires_at": upload.expires_at,
        }
    )
