"""FastAPI application for the standalone web product.

One public process serves the SPA, the account API and the question-answering
SSE stream. It owns accounts, conversations, retention and every credential.
The Pi runtime is a separate loopback process reached through ``/internal``.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings, load_settings
from .errors import ApiError
from .routers import admin, admin_corpus, auth, chat, internal, internal_knowledge, internal_web, media, site, providers, response_preferences, sms_recovery
from .services.retention import purge_expired
from .state import build_state


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async def loop() -> None:
            while True:
                try:
                    await asyncio.to_thread(purge_expired, services.db, settings, services.uploads)
                except Exception:
                    pass
                await asyncio.sleep(3600)

        task = asyncio.create_task(loop())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(
        title="Citrus Web",
        version="1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    services = build_state(settings)
    app.state.services = services
    if settings.bootstrap_admin_username and settings.bootstrap_admin_password:
        services.users.ensure_admin(
            settings.bootstrap_admin_username, settings.bootstrap_admin_password
        )

    for module in (auth, chat, media, site, internal, internal_knowledge, internal_web, providers, response_preferences, sms_recovery):
        app.include_router(module.router)
    app.include_router(admin_corpus.router)
    if not services.db.invitation_ledger:
        app.include_router(admin.router)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or "web_" + uuid.uuid4().hex[:12]
        started = time.time()
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        response.headers["X-Elapsed-Ms"] = str(int((time.time() - started) * 1000))
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError):
        # Validation errors can contain submitted credentials or arbitrary user-controlled keys.
        fields = {
            "username", "identifier", "email", "password", "replacement", "code", "invite",
            "phone", "text", "messages", "model", "provider", "provider_model", "submission_id", "web_enabled",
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
        return JSONResponse(status_code=exc.status_code, content=exc.payload())

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal_error", "message": "服务内部错误", "detail": {}}},
        )

    @app.get("/health")
    async def health(request: Request) -> dict:
        runtime, model_ready, knowledge = await asyncio.gather(
            services.runtime.health(), internal.official_model_ready(request), services.retrieval.health(),
        )
        return {
            "status": "ok",
            "service": "citrusweb-api",
            "version": "1.0",
            "registration_mode": settings.registration_mode,
            "queue": services.queue.snapshot(),
            "users": services.users.stats(),
            "retention_days": settings.conversation_retention_days,
            "knowledge": knowledge,
            "academic": {"enabled": settings.academic_enabled},
            "model_configured": model_ready,
            "runtime": runtime,
        }

    @app.get("/version")
    def version() -> dict:
        return {"version": "1.0", "api": ["auth", "chat", "media", "site"], "runtime": settings.runtime_base}

    _mount_frontend(app, settings)
    return app


def _mount_frontend(app: FastAPI, settings: Settings) -> None:
    dist = Path(settings.frontend_dir)
    index = dist / "index.html"
    if not index.is_file():
        @app.get("/")
        def placeholder() -> JSONResponse:
            return JSONResponse(
                {
                    "service": "citrus-web",
                    "status": "frontend_not_built",
                    "hint": "运行 cd web && npm run build 生成静态站点",
                }
            )
        return

    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/")
    def index_page() -> FileResponse:
        return FileResponse(index)

    @app.get("/{path:path}", response_model=None)
    def spa(path: str):
        if path.startswith(("api/", "internal/", "assets/")):
            return JSONResponse(status_code=404, content={"error": {"code": "not_found", "message": "接口不存在"}})
        candidate = (dist / path).resolve()
        try:
            candidate.relative_to(dist.resolve())
        except ValueError:
            return FileResponse(index)
        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index)


app = create_app()
