"""FastAPI application factory."""

from __future__ import annotations

import time
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .config import load_settings
from .errors import ApiError
from .state import build_state


def create_app(settings=None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(title="CitrusScholar V3 Gateway", version="1.0", docs_url=None, redoc_url=None)
    app.state.services = build_state(settings)

    from .routers import account, admin, internal_knowledge, internal_web, knowledge, model, release, sms_recovery, web

    for module in (account, model, knowledge, web, release, internal_web, internal_knowledge, sms_recovery):
        app.include_router(module.router)
    if not app.state.services.db.invitation_ledger:
        app.include_router(admin.router)
        app.include_router(account.admin_router)
        app.include_router(model.admin_router)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or "req_" + uuid.uuid4().hex[:12]
        started = time.time()
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        response.headers["X-Elapsed-Ms"] = str(int((time.time() - started) * 1000))
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError):
        # Validation errors can contain submitted credentials or arbitrary user-controlled keys.
        fields = {
            "username", "identifier", "email", "password", "replacement", "code", "invite", "phone",
            "text", "messages", "model", "provider", "provider_model", "submission_id",
        }
        invalid = sorted({
            error["loc"][1] for error in exc.errors()
            if len(error.get("loc", ())) > 1 and error["loc"][0] == "body" and error["loc"][1] in fields
        })
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "invalid_request", "message": "请检查提交的内容", "detail": {"fields": invalid}}},
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.detail["error"]})

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal_error", "message": "服务内部错误", "detail": {}}},
        )

    @app.get("/health")
    def health() -> dict:
        services = app.state.services
        return {
            "status": "ok",
            "service": "citrusscholar-v3-gateway",
            "version": "1.0",
            "invite_required": services.settings.invite_required,
            "knowledge_engine": "ragflow",
            "ragflow_configured": bool(services.settings.ragflow_key),
            "deepseek_configured": bool(services.settings.deepseek_key),
            "web_search_available": services.web.capabilities()["search"]["available"],
            "web_browse_available": services.web.capabilities()["browse"]["available"],
            "model_upstream_configured": bool(services.settings.upstream_key),
        }

    @app.get("/version")
    def version() -> dict:
        return {"version": "1.0", "api": ["account/v1", "model/v1", "knowledge/v1", "web/v1", "release/v1"]}

    return app


app = create_app()
