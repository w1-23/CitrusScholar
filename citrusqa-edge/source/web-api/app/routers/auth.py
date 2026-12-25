"""Auth API: independent email accounts, JWT, verification codes.

Accounts here are completely separate from the Desktop product: a Desktop
credential cannot log in on the web and a web credential cannot log in on the
Desktop client.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..deps import current_user, state_of
from ..errors import ApiError, forbidden
from ..security import issue_token
from ..services import mailer
from ..services.sms_recovery import SmsSignup, client_identity
from ..services.users import User

router = APIRouter(prefix="/api/auth", tags=["auth"])


class RegisterBody(BaseModel):
    email: str = Field(default="", max_length=190)
    phone: str = Field(default="", max_length=64)
    password: str = Field(min_length=8, max_length=128)
    code: str = ""
    invite: str = ""
    display_name: str = ""
    username: str = Field(default="", max_length=32)


class LoginBody(BaseModel):
    email: str = ""
    identifier: str = ""
    password: str

    @property
    def account(self) -> str:
        return (self.identifier or self.email or "").strip()


class CodeBody(BaseModel):
    email: str
    purpose: str = "register"


class PasswordBody(BaseModel):
    current: str
    new: str


@router.post("/register")
def register(body: RegisterBody, request: Request) -> dict:
    state = state_of(request)
    settings = state.settings
    state.limiter.register_from(_client_ip(request))

    def verify_phone(phone):
        peer = client_identity(request.client.host if request.client else "unknown")
        service = SmsSignup("web", state.db.connect, settings.jwt_secret)
        return service.verify(phone, body.code.strip(), peer)

    user = state.users.register(
        body.email,
        body.password,
        invite=body.invite,
        code=body.code,
        display_name=body.display_name,
        username=body.username,
        phone=body.phone,
        verify_phone=verify_phone,
    )
    state.audit.record("account.register", user_id=user.id, target=user.username or user.email)
    token, expires = issue_token(
        settings.jwt_secret, user.id, user.token_version, settings.jwt_ttl_seconds, role=user.role
    )
    return {"token": token, "expires_at": expires, "user": user.public(), "quota": state.quota.summary(user)}


@router.post("/login")
def login(body: LoginBody, request: Request) -> dict:
    state = state_of(request)
    address = body.account.lower()
    if not address:
        raise ApiError("missing_account", "请输入邮箱或用户名", 400)
    state.limiter.login_from(_client_ip(request))
    state.limiter.ensure_not_locked(address)
    try:
        user = state.users.authenticate(body.account, body.password)
    except ApiError as exc:
        if exc.code == "bad_credentials":
            state.limiter.record_failure(address)
        raise
    state.limiter.clear_failures(address)
    state.audit.record("account.login", user_id=user.id, target=user.email)
    token, expires = issue_token(
        state.settings.jwt_secret, user.id, user.token_version, state.settings.jwt_ttl_seconds, role=user.role
    )
    return {"token": token, "expires_at": expires, "user": user.public(), "quota": state.quota.summary(user)}


@router.post("/verification/send")
def send_code(body: CodeBody, request: Request) -> dict:
    state = state_of(request)
    if state.settings.registration_mode != "email":
        raise forbidden("当前注册方式不需要邮箱验证码")
    purpose = "register" if body.purpose == "register" else "reset"
    code = state.users.request_code(body.email, purpose)
    mailer.send_code(state.settings, body.email.strip().lower(), code)
    state.audit.record("account.code", target=body.email.strip().lower()[:80], detail={"purpose": purpose})
    return {"ok": True, "expires_in": 600}


@router.get("/me")
def me(request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    return {"user": user.public(), "quota": state.quota.summary(user)}


@router.post("/password")
def change_password(body: PasswordBody, request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    state.users.change_password(user, body.current, body.new)
    state.audit.record("account.password", user_id=user.id)
    fresh = state.users.by_id(user.id)
    assert fresh is not None
    token, expires = issue_token(
        state.settings.jwt_secret, fresh.id, fresh.token_version, state.settings.jwt_ttl_seconds, role=fresh.role
    )
    return {"ok": True, "token": token, "expires_at": expires}


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "unknown")[:64]
