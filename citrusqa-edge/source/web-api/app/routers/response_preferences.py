"""Read or replace the authenticated account's active response preferences."""

from fastapi import APIRouter, Depends, Request, Response

from ..deps import current_user, state_of
from ..services.response_preferences import Preferences, read_preferences, save_preferences
from ..services.users import User

router = APIRouter(prefix="/api/auth/response-preferences", tags=["auth"])


@router.get("")
def get_preferences(request: Request, response: Response, user: User = Depends(current_user)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return {"preferences": read_preferences(state_of(request).db, user.id)}


@router.put("")
def put_preferences(record: Preferences, request: Request, response: Response, user: User = Depends(current_user)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return {"preferences": save_preferences(state_of(request).db, user.id, record)}
