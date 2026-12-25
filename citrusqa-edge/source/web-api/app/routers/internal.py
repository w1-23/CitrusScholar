"""Pi runtime routes for academic retrieval and the shared official model gateway."""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Body, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..deps import internal_guard, state_of
from ..errors import ApiError, unavailable
from ..services.corpus_candidates import record_candidates
from .internal_web import bridge_json, bridge_target, require_loopback, runtime_search_scope

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(require_loopback), Depends(internal_guard)])

_DEFAULT_SESSION = "citrusweb-" + secrets.token_hex(8)


@router.post("/academic/search")
async def academic_search(request: Request, body: dict = Body(...)) -> JSONResponse:
    state = state_of(request)
    if not state.settings.academic_enabled:
        raise unavailable("外部学术库未启用", "academic_disabled")
    status, payload = await bridge_json(
        request, "academic/search", body, timeout=state.settings.academic_timeout,
        search_scope=runtime_search_scope(request, body)
    )
    if status == 200:
        state.audit.record("internal.academic", target=str(payload.get("query") or "")[:100], detail={"hits": len(payload.get("results") or [])})
    response = JSONResponse(status_code=status, content=payload)
    if status == 200:
        from starlette.background import BackgroundTask

        response.background = BackgroundTask(record_candidates, payload)
    return response


@router.get("/model/catalog")
async def load_official_catalog(request: Request) -> dict:
    try:
        status, catalog = await bridge_json(request, "model/catalog", timeout=5.0)
    except ApiError:
        raise unavailable("模型服务不可用", "model_unconfigured") from None
    if status != 200 or not isinstance(catalog.get("models"), list):
        raise unavailable("模型服务不可用", "model_unconfigured")
    default_tier = catalog.get("default_tier")
    models = catalog["models"]
    if not isinstance(default_tier, str) or not all(
        isinstance(model, dict) and isinstance(model.get("model_id"), str) for model in models
    ):
        raise unavailable("模型目录暂不可用", "model_unconfigured")
    if not any(model.get("enabled") and model["model_id"] == default_tier for model in models):
        raise unavailable("官方模型目录缺少默认档位", "model_unconfigured")
    return {"default_tier": default_tier, "models": models}


async def resolve_official_model(request: Request, model_tier: str | None = None) -> dict:
    catalog = await load_official_catalog(request)
    tier = model_tier or catalog["default_tier"]
    for model in catalog["models"]:
        if model.get("enabled") and model["model_id"] == tier:
            return model
    raise ApiError("model_unknown", "未知官方模型档位", 400)


@router.post("/model/v1/chat/completions", response_model=None)
async def chat_completions(
    request: Request, body: dict = Body(...), x_citrus_model_tier: str = Header(default="")
) -> JSONResponse | StreamingResponse:
    settings = state_of(request).settings
    operation = "model/chat/completions"
    try:
        url, headers = bridge_target(request, operation)
    except ApiError:
        raise unavailable("模型服务未配置", "model_unconfigured") from None

    payload = dict(body)
    requested = payload.get("model", "")
    if not isinstance(requested, str):
        raise ApiError("model_unknown", "未知官方模型档位", 400)
    if requested in {"", "citrusweb", "default", settings.upstream_model}:
        requested = ""
    if x_citrus_model_tier and requested and requested != x_citrus_model_tier:
        raise ApiError("model_mismatch", "模型档位不一致", 400)
    payload["model"] = x_citrus_model_tier or requested
    payload.pop("stream_options", None)
    max_tokens = payload.get("max_tokens")
    if max_tokens is not None and (type(max_tokens) is not int or max_tokens < 1):
        raise ApiError("invalid_max_tokens", "输出令牌数须为正整数", 400)
    if settings.max_output_tokens:
        payload["max_tokens"] = min(max_tokens or settings.max_output_tokens, settings.max_output_tokens)
    session = (request.headers.get("x-opencode-session") or _DEFAULT_SESSION)[:120]

    if not payload.get("stream"):
        status, result = await bridge_json(request, operation, payload, timeout=settings.upstream_timeout, session=session)
        return JSONResponse(status_code=status, content=result)

    headers["X-Citrus-Session"] = session
    timeout = httpx.Timeout(settings.upstream_timeout, connect=2.0)

    async def relay() -> AsyncIterator[bytes]:
        code = "upstream_error"
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                async with client.stream("POST", url, json=payload, headers=headers) as response:
                    if response.status_code == 200 and response.headers.get("content-type", "").startswith("text/event-stream"):
                        async for chunk in response.aiter_bytes():
                            yield chunk
                        return
                    if response.status_code == 404:
                        code = "model_unknown"
        except httpx.HTTPError:
            code = "upstream_unreachable"
        frame = json.dumps({"error": {"code": code, "message": "模型通道中断"}}, ensure_ascii=False)
        yield f"data: {frame}\n\n".encode()

    return StreamingResponse(relay(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


async def official_model_ready(request: Request) -> bool:
    try:
        await load_official_catalog(request)
    except ApiError:
        return False
    return True


@router.get("/health")
async def internal_health(request: Request) -> dict:
    state = state_of(request)
    return {
        "status": "ok",
        "model_configured": await official_model_ready(request),
        "knowledge_configured": state.retrieval.configured,
        "academic_enabled": state.settings.academic_enabled,
    }
