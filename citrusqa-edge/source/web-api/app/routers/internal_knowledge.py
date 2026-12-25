"""Authenticated research corpus tools for the Web Pi runtime."""
from __future__ import annotations

import os
import re
from pathlib import Path
from ipaddress import ip_address
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, Header, Request, Response
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..deps import current_user, internal_guard, state_of
from ..errors import ApiError, forbidden, unauthorized
from ..retrieval.citation_pdf import resolve_citation_pdf, resolve_library_citations
from ..retrieval.knowledge import SearchResult, SourceContext, SourceDocument
from ..services.users import User

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ACCOUNT = re.compile(r"usr_[A-Za-z0-9_-]{1,100}")


def require_runtime_user(
    request: Request,
    response: Response,
    x_web_internal_token: str = Header(default=""),
    x_citrus_user_id: str = Header(default=""),
) -> User:
    try:
        local = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if not local or any(name in request.headers for name in ("forwarded", "x-forwarded-for", "x-real-ip")):
        raise forbidden()
    internal_guard(request, x_web_internal_token=x_web_internal_token, authorization="")
    if not _ACCOUNT.fullmatch(x_citrus_user_id):
        raise unauthorized("缺少 Web 用户身份")
    user = state_of(request).users.by_id(x_citrus_user_id)
    if user is None or user.status != "active":
        raise unauthorized("Web 用户未授权")
    response.headers["Cache-Control"] = "private, no-store"
    return user


router = APIRouter(include_in_schema=False)
_INTERNAL = "/internal/knowledge"


ExactField = Literal["species", "disease", "research_method", "title", "doi"]
ExactValue = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=10, ge=1, le=12, strict=True)
    library: Literal["core", "supplement"] | None = None
    filters: dict[ExactField, ExactValue] = Field(default_factory=dict)


@router.post(_INTERNAL + "/search")
async def search(body: SearchRequest, request: Request, user: User = Depends(require_runtime_user)) -> SearchResult:
    state = state_of(request)
    query = body.query.strip()
    if not query:
        raise ApiError("empty_query", "检索词为空", 400)
    options = {}
    if body.library is not None:
        options["library"] = body.library
    if body.filters:
        options["filters"] = body.filters
    result = await state.retrieval.search(user.id, query, body.limit, **options)
    state.audit.record("internal.knowledge.search", user_id=user.id, detail={"hits": len(result.results), "limit": body.limit})
    return result


def validate_ids(source_id: str, chunk_id: str | None = None):
    if not _ID.fullmatch(source_id) or (chunk_id is not None and not _ID.fullmatch(chunk_id)):
        raise ApiError("source_unknown", "未找到该文献或片段", 404)


@router.get(_INTERNAL + "/sources/{source_id}")
async def document(request: Request, source_id: str, user: User = Depends(require_runtime_user)) -> SourceDocument:
    validate_ids(source_id)
    return await state_of(request).retrieval.source(user.id, source_id)


@router.get(_INTERNAL + "/sources/{source_id}/chunks/{chunk_id}", response_model_exclude_none=True)
async def chunk(request: Request, source_id: str, chunk_id: str,
                user: User = Depends(require_runtime_user)) -> SourceContext:
    validate_ids(source_id, chunk_id)
    return await state_of(request).retrieval.source(user.id, source_id, chunk_id)


class CitationPdfRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["web", "paper"]
    doi: str = Field(default="", max_length=512)
    url: str = Field(default="", max_length=2048)


@router.post("/api/chat/citations/resolve-pdf")
def browser_citation_pdf(body: CitationPdfRequest, response: Response,
                         user: User = Depends(current_user)) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    location = os.environ.get("CITRUSWEB_CITATION_REGISTRY", "")
    registry = Path(location)
    source = resolve_citation_pdf(registry, **body.model_dump()) if registry.is_absolute() else None
    return {"source": source}


class LibraryCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str = Field(min_length=1, max_length=32)
    doi: str | None = Field(default=None, max_length=512)
    url: str | None = Field(default=None, max_length=2048)
    title: str | None = Field(default=None, max_length=2000)
    authors: Annotated[str, Field(max_length=4000)] | Annotated[list[Annotated[str, Field(max_length=300)]], Field(max_length=100)] | None = None
    year: Annotated[str, Field(max_length=32)] | int | None = None
    source_name: str | None = Field(default=None, max_length=500)


class LibraryCitationBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    citations: list[LibraryCitation] = Field(max_length=150)


def _library_match(body: LibraryCitationBatch, response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    registry = Path(os.environ.get("CITRUSWEB_CITATION_REGISTRY", ""))
    rows = [citation.model_dump(include={"kind", "doi", "url"}) for citation in body.citations]
    sources = resolve_library_citations(registry, rows) if registry.is_absolute() else [None] * len(rows)
    return {"sources": sources}


@router.post("/api/chat/citations/resolve-library")
def browser_library_citations(body: LibraryCitationBatch, response: Response,
                              user: User = Depends(current_user)) -> dict:
    return _library_match(body, response)


@router.post(_INTERNAL + "/citations/resolve-library")
def runtime_library_citations(body: LibraryCitationBatch, response: Response,
                              user: User = Depends(require_runtime_user)) -> dict:
    return _library_match(body, response)


@router.get("/api/chat/sources/{source_id}", response_model_exclude_unset=True)
async def browser_document(request: Request, response: Response, source_id: str,
                           user: User = Depends(current_user)) -> SourceDocument:
    validate_ids(source_id)
    if not source_id.startswith(("doc_a_", "evo_")):
        raise ApiError("source_unknown", "未找到该文献", 404)
    response.headers["Cache-Control"] = "private, no-store"
    return await state_of(request).retrieval.source(user.id, source_id)


@router.get("/api/chat/sources/{source_id}/pdf")
async def browser_pdf(request: Request, source_id: str, user: User = Depends(current_user)):
    validate_ids(source_id)
    if not source_id.startswith("doc_a_"):
        raise ApiError("pdf_unavailable", "没有已核验的 PDF", 404)
    return await state_of(request).retrieval.pdf(user.id, source_id)


@router.get("/api/chat/sources/{source_id}/chunks/{chunk_id}", response_model_exclude_none=True)
async def browser_source(request: Request, response: Response, source_id: str, chunk_id: str,
                         user: User = Depends(current_user)) -> SourceContext:
    validate_ids(source_id, chunk_id)
    if not source_id.startswith(("doc_a_", "evo_")):
        raise ApiError("source_unknown", "未找到该文献或片段", 404)
    response.headers["Cache-Control"] = "private, no-store"
    return await state_of(request).retrieval.source(user.id, source_id, chunk_id, include_markdown=True)


_DESKTOP_PDF_ID = re.compile(r"doc_a_[0-9a-f]{32}")


@router.post("/api/desktop/citations/resolve-library")
async def desktop_library_citations(body: LibraryCitationBatch, response: Response,
                                    authorization: str = Header(default="")) -> dict:
    if not re.fullmatch(r"Bearer [A-Za-z0-9._~+/=-]{1,2048}", authorization, re.I):
        raise unauthorized()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25, connect=2), trust_env=False,
                                     follow_redirects=False) as client:
            upstream = await client.post("http://127.0.0.1:8083/knowledge/v1/citations/resolve-library",
                json=body.model_dump(), headers={"Authorization": authorization})
        if upstream.status_code == 401:
            raise unauthorized()
        if upstream.status_code == 403:
            raise forbidden()
        upstream.raise_for_status()
        sources = upstream.json().get("sources")
        if not isinstance(sources, list) or len(sources) != len(body.citations):
            raise ValueError("Invalid citation match count")
    except (httpx.HTTPError, ValueError, AttributeError):
        raise ApiError("source_unavailable", "无法查询库内文献", 502) from None
    response.headers["Cache-Control"] = "private, no-store"
    return {"sources": sources}


@router.get("/api/desktop/sources/{source_id}/pdf")
async def desktop_pdf(source_id: str, authorization: str = Header(default="")) -> StreamingResponse:
    """Serve Desktop-account PDFs through the authenticated loopback gateway."""
    if not re.fullmatch(r"Bearer [A-Za-z0-9._~+/=-]{1,2048}", authorization, re.I):
        raise unauthorized()
    if not _DESKTOP_PDF_ID.fullmatch(source_id):
        raise ApiError("pdf_unavailable", "没有已核验的 PDF", 404)
    client = httpx.AsyncClient(timeout=httpx.Timeout(55, connect=2), trust_env=False, follow_redirects=False)
    try:
        upstream = await client.send(client.build_request(
            "GET", f"http://127.0.0.1:8083/knowledge/v1/sources/{source_id}/pdf",
            headers={"Authorization": authorization, "Accept": "application/pdf"},
        ), stream=True)
    except httpx.HTTPError:
        await client.aclose()
        raise ApiError("pdf_unavailable", "无法读取文献 PDF", 502) from None
    except BaseException:
        await client.aclose()
        raise

    async def close_stream():
        try:
            await upstream.aclose()
        finally:
            await client.aclose()

    if upstream.status_code != 200 or upstream.headers.get("Content-Type") != "application/pdf":
        status = upstream.status_code
        await close_stream()
        if status == 401:
            raise unauthorized()
        if status == 403:
            raise forbidden()
        if status == 404:
            raise ApiError("pdf_unavailable", "没有已核验的 PDF", 404)
        raise ApiError("pdf_unavailable", "无法读取文献 PDF", 502)

    async def bytes_with_cleanup():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await close_stream()

    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
               "Content-Disposition": 'inline; filename="document.pdf"'}
    length = upstream.headers.get("Content-Length", "")
    if length.isdecimal():
        headers["Content-Length"] = length
    return StreamingResponse(bytes_with_cleanup(), media_type="application/pdf", headers=headers,
                             background=BackgroundTask(close_stream))
