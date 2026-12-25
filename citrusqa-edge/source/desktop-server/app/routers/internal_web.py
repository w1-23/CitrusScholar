"""Protected loopback gateway for the standalone Web API."""
from __future__ import annotations

import hmac
import json
from collections.abc import AsyncIterator
from ipaddress import ip_address

import httpx
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse

from ..deps import state_of
from ..errors import ApiError, forbidden, unauthorized
from .model import ChatBody
from .research_models import AcademicSearchBody, FetchBody, SearchBody


def require_public_web_client(request: Request, x_citrus_public_web_token: str = Header(default="")) -> None:
    try:
        local = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if not local or any(header in request.headers for header in ("forwarded", "x-forwarded-for", "x-real-ip")):
        raise forbidden()
    expected = state_of(request).settings.public_web_token
    if not expected:
        raise ApiError("public_web_unconfigured", "联网服务未配置", 503)
    if not hmac.compare_digest(x_citrus_public_web_token.encode(), expected.encode()):
        raise unauthorized("内部调用未授权")


router = APIRouter(prefix="/internal/web", include_in_schema=False, dependencies=[Depends(require_public_web_client)])


def web_search_scope(request: Request) -> str:
    value = request.headers.get("x-citrus-search-scope", "").strip()
    if len(value) > 256:
        raise ApiError("bad_search_scope", "检索会话标识无效", 400)
    return f"web:{value}" if value else ""


@router.post("/search")
async def search(body: SearchBody, request: Request, scope: str = Depends(web_search_scope)) -> dict:
    return await state_of(request).web.research.web(scope, **body.model_dump())


@router.post("/browse")
async def browse(body: FetchBody, request: Request, scope: str = Depends(web_search_scope)) -> dict:
    return await state_of(request).web.browse(scope=scope, **body.model_dump())


@router.post("/academic/search")
async def academic_search(body: AcademicSearchBody, request: Request, scope: str = Depends(web_search_scope)) -> dict:
    state = state_of(request)
    result = await state.web.research.papers(scope, **body.model_dump())
    state.audit.record("internal.academic", target=result["query"][:120], detail={"providers": result["providers"]})
    return result


@router.get("/model/catalog")
def model_catalog(request: Request) -> dict:
    catalog = state_of(request).upstream.catalog()
    if not catalog["upstream"]["configured"]:
        raise ApiError("model_unconfigured", "模型服务未配置", 503)
    return {"default_tier": catalog["default_tier"], "models": catalog["models"]}


@router.post("/model/chat/completions", response_model=None)
async def model_completions(
    body: ChatBody, request: Request, x_citrus_session: str = Header(default="")
) -> dict | StreamingResponse:
    state = state_of(request)
    tier_id = body.model or state.settings.default_tier
    tier = state.upstream.tier(tier_id)
    if not state.settings.upstream_base or not state.settings.upstream_key:
        raise ApiError("model_unconfigured", "模型服务未配置", 503)
    payload = body.model_dump(exclude_none=True)
    if body.max_tokens is not None and body.max_tokens < 1:
        raise ApiError("invalid_max_tokens", "输出令牌数须大于零", 400)
    payload["max_tokens"] = min(body.max_tokens or tier.max_output_tokens, tier.max_output_tokens)
    session = x_citrus_session.strip()[:120]
    if not body.stream:
        try:
            return await state.upstream.complete_json(tier_id, payload, session=session)
        except (ApiError, httpx.HTTPError, ValueError):
            raise ApiError("upstream_error", "模型通道错误", 502) from None

    async def stream() -> AsyncIterator[bytes]:
        try:
            async for chunk in state.upstream.complete(tier_id, payload, session=session):
                yield chunk
        except (ApiError, httpx.HTTPError):
            frame = json.dumps({"error": {"code": "upstream_error", "message": "模型通道中断"}}, ensure_ascii=False)
            yield f"data: {frame}\n\n".encode()

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
