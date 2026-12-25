"""Relay Pi public web tools to the Desktop gateway over loopback."""
from __future__ import annotations

import hashlib
import re
from ipaddress import ip_address

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from ..services.corpus_candidates import record_candidates

from ..deps import internal_guard, state_of
from ..errors import ApiError, forbidden, unavailable


def require_loopback(request: Request) -> None:
    try:
        local = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if not local or any(header in request.headers for header in ("forwarded", "x-forwarded-for", "x-real-ip")):
        raise forbidden()


router = APIRouter(prefix="/internal/web", dependencies=[Depends(require_loopback), Depends(internal_guard)])


def bridge_target(request: Request, operation: str) -> tuple[str, dict[str, str]]:
    settings = state_of(request).settings
    if not settings.public_web_token or not 1 <= settings.public_web_port <= 65535:
        raise unavailable("联网服务未配置", "public_web_unconfigured")
    return (
        f"http://127.0.0.1:{settings.public_web_port}/internal/web/{operation}",
        {"X-Citrus-Public-Web-Token": settings.public_web_token},
    )


async def bridge_json(
    request: Request, operation: str, body: dict | None = None, *, timeout: float = 30.0,
    session: str = "", search_scope: str = "",
) -> tuple[int, dict]:
    url, headers = bridge_target(request, operation)
    if session:
        headers["X-Citrus-Session"] = session
    if search_scope:
        headers["X-Citrus-Search-Scope"] = search_scope
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=2.0), trust_env=False) as client:
            if body is None:
                response = await client.get(url, headers=headers)
            else:
                response = await client.post(url, json=body, headers=headers)
    except httpx.TimeoutException:
        raise ApiError("public_web_timeout", "联网服务超时", 504) from None
    except httpx.HTTPError:
        raise unavailable("联网服务无法连接", "public_web_unavailable") from None

    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and (response.status_code == 200 or (
        400 <= response.status_code < 600 and isinstance(payload.get("error"), dict)
    )):
        return response.status_code, payload
    raise ApiError("public_web_bad_response", "联网服务返回异常", 502)


def runtime_search_scope(request: Request, body: dict) -> str:
    # These identifiers come from the authenticated loopback runtime. Its turn binds
    # the user and conversation from the authenticated chat entry point.
    user_id = request.headers.get("x-citrus-user-id", "")
    conversation_id = request.headers.get("x-citrus-conversation-id", "")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", user_id) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", conversation_id):
        state = state_of(request)
        user = state.users.by_id(user_id)
        if user is None or user.status != "active":
            raise forbidden()
        state.conversations.get(user, conversation_id)
        return hashlib.sha256(f"web:{user_id}:{conversation_id}".encode()).hexdigest()
    if user_id or conversation_id or body.get("cursor") or body.get("browse_cursor"):
        raise forbidden()
    return ""


async def _relay(request: Request, operation: str, body: dict) -> JSONResponse:
    status, payload = await bridge_json(request, operation, body, search_scope=runtime_search_scope(request, body))
    response = JSONResponse(status_code=status, content=payload)
    if status == 200 and operation == 'browse' and payload.get('markdown') and not payload.get('truncated'):
        response.background = BackgroundTask(record_candidates, payload, read=True)
    return response


@router.post("/search")
async def search(request: Request, body: dict) -> JSONResponse:
    return await _relay(request, "search", body)


@router.post("/browse")
async def browse(request: Request, body: dict) -> JSONResponse:
    return await _relay(request, "browse", body)
