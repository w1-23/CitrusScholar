"""Loopback bridge for signup and recovery SMS against the Desktop account store."""
from __future__ import annotations

import os
import time
from hmac import compare_digest
from ipaddress import ip_address

from fastapi import APIRouter, BackgroundTasks, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..deps import state_of
from ..errors import ApiError, forbidden
from ..security import hash_password
from ..services.sms_provider import EXPIRES_IN, RETRY_AFTER, unavailable
from ..services.sms_recovery import SmsRecovery, SmsSignup, client_identity
from ..services.users import _normalize_phone

router = APIRouter(prefix="/internal/account-recovery/sms", include_in_schema=False)


class SendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: str = Field(min_length=1, max_length=64)


class ResetBody(SendBody):
    code: str = Field(min_length=1, max_length=32)
    replacement: str = Field(min_length=8, max_length=128)


def _locate(conn, phone):
    row = conn.execute("SELECT u.id FROM account_phones p JOIN users u ON u.id=p.account_id "
                       "WHERE p.phone=? AND u.status='active' AND u.role='user'", (phone,)).fetchone()
    return row[0] if row else None


def _update(conn, user_id, replacement_hash):
    if conn.execute("UPDATE users SET password_hash=? WHERE id=? AND status='active' AND role='user'",
                    (replacement_hash,user_id)).rowcount != 1:
        return False
    conn.execute("INSERT INTO account_session_versions(account_id,version) VALUES(?,1) "
                 "ON CONFLICT(account_id) DO UPDATE SET version=version+1", (user_id,))
    conn.execute("UPDATE recovery_codes SET used_at=? WHERE user_id=? AND used_at IS NULL", (int(time.time()),user_id))
    return True


def _peer(request):
    try:
        loopback = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        loopback = False
    if not loopback or any(name in request.headers for name in ("forwarded", "x-forwarded-for", "x-real-ip")):
        raise forbidden()
    token = os.environ.get("CITRUS_SMS_BRIDGE_TOKEN", "").strip()
    if len(token) < 32 or not token.isascii():
        raise unavailable()
    if not compare_digest(token.encode(), request.headers.get("x-citrus-sms-bridge", "").encode()):
        raise forbidden()
    return client_identity(request.headers.get("x-citrus-recovery-client", ""))


def _context(request, response, body):
    peer = _peer(request)
    response.headers["Cache-Control"] = "no-store"
    phone = _normalize_phone(body.phone)
    return state_of(request), phone, peer


def _begin(request, response, body, action):
    state, phone, peer = _context(request, response, body)
    service = SmsRecovery("desktop", state.db.session, state.settings.jwt_secret, _locate, _update, hash_password)
    provider = service.provider()
    service.guard(action, phone, peer)
    return state, service, provider, phone


def _send_result():
    return {"ok": True, "expires_in": EXPIRES_IN, "retry_after": RETRY_AFTER}


def _phone_registered(conn, phone):
    return conn.execute("SELECT 1 FROM account_phones WHERE phone=?", (phone,)).fetchone() is not None


@router.post("/signup/send")
def send_signup(body: SendBody, request: Request, response: Response, background: BackgroundTasks):
    state, phone, peer = _context(request, response, body)
    if state.settings.registration_mode != "phone":
        raise ApiError("signup_sms_not_applicable", "当前注册方式不需要短信验证码", 403)
    service = SmsSignup("desktop", state.db.session, state.settings.jwt_secret)
    provider = service.provider()
    service.guard("send", phone, peer)
    task = service.prepare_send(phone, provider, _phone_registered)
    if task is not None:
        background.add_task(task)
    return _send_result()


@router.post("/send")
def send(body: SendBody, request: Request, response: Response, background: BackgroundTasks):
    _, service, provider, phone = _begin(request, response, body, "send")
    task = service.prepare_send(phone, provider)
    if task is not None:
        background.add_task(task)
    return _send_result()


@router.post("/reset")
def reset(body: ResetBody, request: Request, response: Response):
    state, service, provider, phone = _begin(request, response, body, "reset")
    user = service.reset(phone, body.code.strip(), body.replacement, provider)
    state.audit.record("account.recovery.sms.reset", user_id=user)
    return {"ok": True}
