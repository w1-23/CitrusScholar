"""Account API: registration, login, profile, admin controls."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..deps import admin_user, current_user, state_of
from ..errors import ApiError
from ..security import issue_token
from ..services.sms_recovery import SmsSignup, client_identity
from ..services.users import User
from ..state import AppState

router = APIRouter(prefix="/account/v1", tags=["account"])


class RegisterBody(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=8, max_length=128)
    invite: str = ""
    phone: str | None = Field(default=None, max_length=64)
    code: str = Field(default="", max_length=32)


class LoginBody(BaseModel):
    username: str
    password: str


class PasswordBody(BaseModel):
    current: str
    new: str


class InviteBody(BaseModel):
    note: str = ""


class StatusBody(BaseModel):
    status: str


@router.get("/registration-mode")
def registration_mode(request: Request) -> dict:
    state = state_of(request)
    mode = state.settings.registration_mode
    if mode == "legacy":
        mode = "invite" if state.settings.invite_required or state.db.invitation_ledger else "open"
    return {"registration_mode": mode}


@router.post("/register")
def register(body: RegisterBody, request: Request) -> dict:
    state = state_of(request)
    if state.settings.registration_mode == "phone":
        service = SmsSignup("desktop", state.db.session, state.settings.jwt_secret)
        peer = client_identity(request.client.host if request.client else "unknown")

        def verify_phone(phone):
            return service.verify(phone, body.code.strip(), peer)

        user = state.users.register_by_phone(body.username, body.password, body.phone,
                                             verify_phone=verify_phone)
    else:
        user = state.users.register(body.username, body.password, body.invite, state.settings.invite_required)
    state.audit.record("account.register", user_id=user.id, target=user.username)
    token, exp = issue_token(state.settings.jwt_secret, user.id, user.role, state.settings.jwt_ttl_seconds, user.session_version)
    return {"token": token, "expires_at": exp, "user": user.public()}


@router.post("/login")
def login(body: LoginBody, request: Request) -> dict:
    state = state_of(request)
    user = state.users.authenticate(body.username, body.password)
    token, exp = issue_token(state.settings.jwt_secret, user.id, user.role, state.settings.jwt_ttl_seconds, user.session_version)
    state.audit.record("account.login", user_id=user.id, target=user.username)
    return {"token": token, "expires_at": exp, "user": user.public()}


@router.get("/me")
def me(request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    return {"user": user.public(), "quota": state.quota.summary(user.id)}


@router.post("/password")
def change_password(body: PasswordBody, request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    state.users.change_password(user.id, body.current, body.new)
    state.audit.record("account.password", user_id=user.id)
    return {"ok": True}


@router.get("/usage")
def usage(request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    summary = state.quota.summary(user.id)
    if not state.settings.enforce_official_inputs:
        summary.pop("official_inputs", None)
    return summary


admin_router = APIRouter(prefix=router.prefix, tags=["account-admin"])


@admin_router.post("/invites")
def create_invite(body: InviteBody, request: Request, admin: User = Depends(admin_user)) -> dict:
    state = state_of(request)
    code = state.users.create_invite(admin.id, body.note)
    state.audit.record("account.invite", user_id=admin.id, target=code)
    return {"invite": code}


@admin_router.get("/invites")
def list_invites(request: Request, admin: User = Depends(admin_user)) -> dict:
    return {"invites": state_of(request).users.list_invites()}


@admin_router.get("/admin/users")
def list_users(request: Request, admin: User = Depends(admin_user)) -> dict:
    return {"users": state_of(request).users.list_users()}


@admin_router.post("/admin/users/{user_id}/status")
def set_status(user_id: str, body: StatusBody, request: Request, admin: User = Depends(admin_user)) -> dict:
    state: AppState = state_of(request)
    state.users.set_status(user_id, body.status)
    state.audit.record("account.status", user_id=admin.id, target=user_id, detail={"status": body.status})
    return {"ok": True}
