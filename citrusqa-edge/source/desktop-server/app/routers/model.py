"""Model gateway: catalog, probe and OpenAI-compatible chat completions.

Provider keys stay server-side. Clients name a logical tier and may carry
`x-citrus-session`, which the gateway forwards to OpenCode Go as
`x-opencode-session` (required by that provider for routing and prompt cache).
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from ..deps import admin_user, current_user, state_of
from ..errors import ApiError
from ..services.upstream import extract_usage
from ..services.users import User
from ..state import AppState

router = APIRouter(prefix="/model/v1", tags=["model"])
admin_router = APIRouter(prefix=router.prefix, tags=["model-admin"])


class ThinkingBody(BaseModel):
    type: Literal["enabled", "disabled"]


class ChatBody(BaseModel):
    model: str = ""
    messages: list[dict]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    tools: list[dict] | None = None
    tool_choice: dict | str | None = None
    thinking: ThinkingBody | None = None
    reasoning_effort: Literal["low", "high", "max"] | None = None


class ProbeBody(BaseModel):
    tier: str = ""


@router.get("/catalog")
def catalog(request: Request, user: User = Depends(current_user)) -> dict:
    state = state_of(request)
    payload = state.upstream.catalog()
    payload["quota"] = state.quota.summary(user.id)
    return payload


@router.get("/usage")
def usage(request: Request, user: User = Depends(current_user)) -> dict:
    return state_of(request).quota.summary(user.id)


@admin_router.post("/probe")
async def probe(body: ProbeBody, request: Request, admin: User = Depends(admin_user)) -> dict:
    """Admin-only upstream round trip; proves the OpenCode Go path and headers."""
    state: AppState = state_of(request)
    tier = body.tier or state.settings.default_tier
    result = await state.upstream.probe(tier)
    state.audit.record("model.probe", user_id=admin.id, target=tier)
    return {
        "tier": tier,
        "upstream_model": state.upstream.tier(tier).upstream_model,
        "session_header": "x-opencode-session",
        **result,
    }


@router.post("/chat/completions")
async def chat_completions(
    body: ChatBody,
    request: Request,
    user: User = Depends(current_user),
    x_citrus_session: str = Header(default=""),
    x_citrus_submission: str = Header(default="", max_length=36),
):
    state: AppState = state_of(request)
    tier_id = body.model or state.settings.default_tier
    if state.settings.enforce_official_inputs:
        state.upstream.tier(tier_id)
        state.quota.admit_official_input(user.id, x_citrus_submission, body.messages)
    else:
        state.quota.ensure_capacity(user.id)
    payload = body.model_dump(exclude_none=True)
    request_id = "req_" + uuid.uuid4().hex[:16]
    session = x_citrus_session.strip()[:128]
    state.audit.record("model.chat", user_id=user.id, target=tier_id, detail={"session": session[:24]})
    if not body.stream:
        raw = bytearray()
        async for chunk in state.upstream.complete(tier_id, payload, session=session):
            raw.extend(chunk)
        document = json.loads(raw.decode("utf-8"))
        document.setdefault("citrus", {})["tier"] = tier_id
        document["citrus"]["request_id"] = request_id
        state.quota.record(user_id=user.id, model=tier_id, usage=document.get("usage"), request_id=request_id)
        return JSONResponse(document)

    async def stream() -> AsyncIterator[bytes]:
        buffer = bytearray()
        try:
            async for chunk in state.upstream.complete(tier_id, payload, session=session):
                buffer.extend(chunk)
                if len(buffer) > 4_000_000:
                    buffer = buffer[-2_000_000:]
                yield chunk
        except ApiError:
            frame = json.dumps({"error": {"code": "upstream_error", "message": "模型通道中断"}})
            yield f"data: {frame}\n\n".encode()
        finally:
            usage = extract_usage(bytes(buffer))
            if usage:
                state.quota.record(user_id=user.id, model=tier_id, usage=usage, request_id=request_id)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Request-Id": request_id, "X-Model-Tier": tier_id},
    )
