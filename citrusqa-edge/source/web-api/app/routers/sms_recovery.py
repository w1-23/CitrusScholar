"""Public signup and recovery SMS for independent account realms."""
from __future__ import annotations

import os
from typing import Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..deps import state_of
from ..errors import ApiError
from ..security import hash_password
from ..services.phone import normalize_mobile
from ..services.sms_provider import EXPIRES_IN, RETRY_AFTER, unavailable
from ..services.sms_recovery import SmsRecovery, SmsSignup, client_identity

router = APIRouter(prefix="/api/auth", tags=["auth"])
_GATEWAY = "http://127.0.0.1:8083/internal/account-recovery/sms"


class SendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    realm: Literal["web", "desktop"] = "web"
    phone: str = Field(min_length=1, max_length=64)


class ResetBody(SendBody):
    code: str = Field(min_length=1, max_length=32)
    replacement: str = Field(min_length=8, max_length=128)


def _locate(conn, phone):
    row = conn.execute("SELECT id FROM users WHERE phone=? AND status='active' AND role='user'", (phone,)).fetchone()
    return row[0] if row else None


def _update(conn, user_id, replacement_hash):
    return conn.execute("UPDATE users SET password_hash=?, token_version = token_version + 1 "
                        "WHERE id=? AND status='active' AND role='user'", (replacement_hash,user_id)).rowcount == 1


def _service(state):
    return SmsRecovery("web", state.db.connect, state.settings.jwt_secret, _locate, _update,
                       lambda value: hash_password(value, min_length=state.settings.password_min_length))


def _send_result():
    return {"ok": True, "expires_in": EXPIRES_IN, "retry_after": RETRY_AFTER}


def _desktop(action, body, phone, peer):
    token = os.environ.get("CITRUS_SMS_BRIDGE_TOKEN", "").strip()
    if len(token) < 32 or not token.isascii():
        raise unavailable()
    payload = body.model_dump(exclude={"realm"})
    payload["phone"] = phone
    try:
        with httpx.Client(timeout=httpx.Timeout(8.0, connect=1.0), trust_env=False, follow_redirects=False) as client:
            response = client.post(f"{_GATEWAY}/{action}", json=payload, headers={
                "X-Citrus-Sms-Bridge": token, "X-Citrus-Recovery-Client": peer,
            })
        result = response.json()
    except (httpx.HTTPError, ValueError):
        raise unavailable() from None
    if not isinstance(result, dict):
        raise unavailable()
    if response.status_code == 200 and result.get("ok") is True:
        return {"ok": True} if action == "reset" else _send_result()
    error = result.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if (response.status_code, code) == (400, "invalid_sms_code"):
        raise ApiError("invalid_sms_code", "短信验证码无效或已过期", 400)
    if (response.status_code, code) == (429, "rate_limited"):
        raise ApiError("rate_limited", "请求过于频繁，请稍后再试", 429)
    if action == "signup/send" and response.status_code == 403 and code == "signup_sms_not_applicable":
        raise ApiError(code, "当前注册方式不需要短信验证码", 403)
    raise unavailable()


def _context(request, response, body):
    response.headers["Cache-Control"] = "no-store"
    phone = normalize_mobile(body.phone)
    # Uvicorn resolves the peer from the trusted reverse proxy. Never select a raw X-Forwarded-For value.
    peer = client_identity(request.client.host if request.client else "unknown")
    return state_of(request), phone, peer


def _begin(request, response, body, action):
    state, phone, peer = _context(request, response, body)
    service = _service(state)
    provider = service.provider() if body.realm == "web" else None
    service.guard(action, phone, peer)
    return state, service, provider, phone, peer


def _phone_registered(conn, phone):
    return conn.execute("SELECT 1 FROM users WHERE phone=?", (phone,)).fetchone() is not None


@router.post("/register/sms/send")
def send_signup(body: SendBody, request: Request, response: Response, background: BackgroundTasks):
    state, phone, peer = _context(request, response, body)
    mode = state.settings.desktop_registration_mode if body.realm == "desktop" else state.settings.registration_mode
    if mode != "phone":
        raise ApiError("signup_sms_not_applicable", "当前注册方式不需要短信验证码", 403)
    service = SmsSignup("web", state.db.connect, state.settings.jwt_secret)
    provider = service.provider() if body.realm == "web" else None
    service.guard("send", phone, peer)
    if body.realm == "desktop":
        return _desktop("signup/send", body, phone, peer)
    task = service.prepare_send(phone, provider, _phone_registered)
    if task is not None:
        background.add_task(task)
    return _send_result()


@router.post("/recovery/sms/send")
def send(body: SendBody, request: Request, response: Response, background: BackgroundTasks):
    _, service, provider, phone, peer = _begin(request, response, body, "send")
    if body.realm == "desktop":
        return _desktop("send", body, phone, peer)
    task = service.prepare_send(phone, provider)
    if task is not None:
        background.add_task(task)
    return _send_result()


@router.post("/recovery/sms/reset")
def reset(body: ResetBody, request: Request, response: Response):
    state, service, provider, phone, peer = _begin(request, response, body, "reset")
    if body.realm == "desktop":
        return _desktop("reset", body, phone, peer)
    if len(body.replacement) < state.settings.password_min_length:
        raise ApiError("weak_password", f"密码至少 {state.settings.password_min_length} 位", 400)
    user = service.reset(phone, body.code.strip(), body.replacement, provider)
    state.audit.record("account.recovery.sms.reset", user_id=user)
    return {"ok": True}
