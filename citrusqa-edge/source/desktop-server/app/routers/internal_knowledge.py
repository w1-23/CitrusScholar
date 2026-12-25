"""Private Web-to-Desktop access to the shared research corpus."""
from __future__ import annotations

import asyncio
import hmac
import re
import uuid
from typing import Annotated, Literal
from ipaddress import ip_address

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..deps import state_of
from ..errors import ApiError, forbidden, unauthorized
from .knowledge import pdf_response

_FILTERS = {"similarity_threshold": 0.20, "vector_similarity_weight": 0.90,
            "metadata_similarity_threshold": 0.25}
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ACCOUNT = re.compile(r"usr_[A-Za-z0-9_-]{1,100}")


def require_web_service(
    request: Request,
    response: Response,
    x_citrus_knowledge_token: str = Header(default=""),
) -> None:
    try:
        local = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if not local or any(name in request.headers for name in ("forwarded", "x-forwarded-for", "x-real-ip")):
        raise forbidden()
    expected = state_of(request).settings.knowledge_read_token
    if len(expected) < 32:
        raise ApiError("knowledge_unconfigured", "知识库尚未配置", 503)
    if not hmac.compare_digest(x_citrus_knowledge_token.encode(), expected.encode()):
        raise unauthorized("内部调用未授权")
    response.headers["Cache-Control"] = "private, no-store"


def require_web_account(x_citrus_user_id: str = Header(default="")) -> str:
    if not _ACCOUNT.fullmatch(x_citrus_user_id):
        raise unauthorized("缺少 Web 用户身份")
    return x_citrus_user_id


router = APIRouter(prefix="/internal/knowledge/v1", include_in_schema=False,
                   dependencies=[Depends(require_web_service)])


ExactField = Literal["species", "disease", "research_method", "title", "doi"]
ExactValue = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=10, ge=1, le=12, strict=True)
    library: Literal["core", "supplement"] | None = None
    filters: dict[ExactField, ExactValue] = Field(default_factory=dict)


@router.post("/search")
async def search(body: SearchRequest, request: Request, account: str = Depends(require_web_account)) -> dict:
    state = state_of(request)
    query = body.query.strip()
    corpus_version = state.engine.corpus_version()
    filters = {**_FILTERS, **body.filters, "library": body.library}
    hits = await asyncio.to_thread(state.engine.search, query, limit=body.limit, filters=filters, require_mapped=True)
    results = [hit.public() for hit in hits]
    return {
        "request_id": "kq_" + uuid.uuid4().hex[:12],
        "corpus_version": corpus_version,
        "results": results[:body.limit],
    }


async def read_source(request: Request, account: str, source_id: str, chunk_id: str | None = None,
                      *, include_markdown=False) -> dict:
    state = state_of(request)
    prefix, _, suffix = source_id.partition("_")
    if prefix not in {"doc", "evo"} or not _ID.fullmatch(suffix) or (chunk_id is not None and not _ID.fullmatch(chunk_id)):
        raise ApiError("source_unknown", "未找到该文献或片段", 404)
    if prefix == "evo":
        raise ApiError("evolved_unavailable", "自进化库暂未接入", 503)
    if chunk_id is not None:
        if include_markdown and source_id.startswith("doc_a_"):
            data = await asyncio.to_thread(state.engine.chunk_context, source_id, chunk_id, include_markdown=True)
        else:
            data = await asyncio.to_thread(state.engine.chunk_context, source_id, chunk_id)
    else:
        data = await asyncio.to_thread(state.engine.source_document, source_id)
    return {"source_type": "core", **data}


@router.get("/sources/{source_id}")
async def source(request: Request, source_id: str, account: str = Depends(require_web_account)) -> dict:
    return await read_source(request, account, source_id)


@router.get("/sources/{source_id}/chunks/{chunk_id}")
async def chunk(request: Request, source_id: str, chunk_id: str, include_markdown: bool = False,
                account: str = Depends(require_web_account)) -> dict:
    return await read_source(request, account, source_id, chunk_id, include_markdown=include_markdown)


@router.get("/sources/{source_id}/pdf")
def source_pdf(request: Request, source_id: str, account: str = Depends(require_web_account)):
    return pdf_response(state_of(request).engine, source_id)


@router.get("/health")
def health(request: Request) -> dict:
    state = state_of(request)
    if state.settings.paper_task_a_registry is not None:
        state.engine.registry.selected_datasets()
        key = state.settings.paper_task_a_ragflow_key
    else:
        key = state.settings.ragflow_key
    if not key:
        raise ApiError("knowledge_unconfigured", "知识库尚未配置", 503)
    return {"status": "ok"}
