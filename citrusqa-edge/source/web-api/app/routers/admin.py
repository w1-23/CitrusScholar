"""Administrator console: users, invitations and live queue.

Only accounts with role ``admin`` may call these endpoints.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..deps import admin_user, state_of
from ..errors import ApiError
from ..services.users import User

router = APIRouter(prefix="/api/admin", tags=["admin"])


class InviteBody(BaseModel):
    note: str = Field(default="", max_length=80)
    max_uses: int = Field(default=100, ge=1, le=10_000)


class StatusBody(BaseModel):
    status: str = Field(pattern="^(active|disabled)$")
    reason: str = Field(default="", max_length=120)


@router.get("/overview")
def overview(request: Request, admin: User = Depends(admin_user)) -> dict:
    state = state_of(request)
    return {
        "users": state.users.stats(),
        "invites": state.invites.stats(),
        "queue": state.queue.snapshot(),
        "retention_days": state.settings.conversation_retention_days,
        "daily_question_limit": state.settings.daily_question_limit,
        "registration_mode": state.settings.registration_mode,
    }


@router.get("/users")
def users(request: Request, q: str = "", limit: int = 50, offset: int = 0, admin: User = Depends(admin_user)) -> dict:
    state = state_of(request)
    rows, total = state.users.list_users(query=q, limit=limit, offset=offset)
    return {"users": rows, "total": total, "limit": limit, "offset": offset}


@router.post("/users/{user_id}/status")
def set_status(user_id: str, body: StatusBody, request: Request, admin: User = Depends(admin_user)) -> dict:
    state = state_of(request)
    if user_id == admin.id:
        raise ApiError("self_status", "不能修改自己的管理员状态", 400)
    state.users.set_status(user_id, body.status, reason=body.reason, actor=admin.username or admin.email)
    state.audit.record(
        "admin.user_status", user_id=admin.id, target=user_id, detail={"status": body.status, "reason": body.reason[:80]}
    )
    return {"ok": True}


@router.get("/invites")
def invites(request: Request, admin: User = Depends(admin_user)) -> dict:
    state = state_of(request)
    return {"invites": [row.public() for row in state.invites.list()], "max_uses": state.settings.invite_max_uses}


@router.post("/invites")
def create_invite(body: InviteBody, request: Request, admin: User = Depends(admin_user)) -> dict:
    state = state_of(request)
    invite = state.invites.create(admin.username or admin.email, note=body.note, max_uses=body.max_uses)
    state.audit.record("admin.invite_create", user_id=admin.id, target=invite.code, detail={"max_uses": invite.max_uses})
    return {"invite": invite.public()}


@router.post("/invites/{invite_id}/revoke")
def revoke_invite(invite_id: str, request: Request, admin: User = Depends(admin_user)) -> dict:
    state = state_of(request)
    state.invites.revoke(invite_id)
    state.audit.record("admin.invite_revoke", user_id=admin.id, target=invite_id)
    return {"ok": True}


@router.get("/queue")
def queue(request: Request, admin: User = Depends(admin_user)) -> dict:
    return state_of(request).queue.snapshot()
