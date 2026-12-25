"""Reserved admin API for a future corpus provider."""

from fastapi import APIRouter, Depends, HTTPException

from ..deps import admin_user

router = APIRouter(prefix="/api/library-admin", include_in_schema=False,
                   dependencies=[Depends(admin_user)])


@router.api_route("/{action:path}", methods=["GET", "PUT", "POST", "DELETE"])
async def integration_disabled():
    raise HTTPException(503, "corpus_integration_disabled")
