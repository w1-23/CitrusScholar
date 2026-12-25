"""Web search, page fetch and academic metadata endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..deps import current_user, state_of
from ..errors import ApiError
from ..services import academic
from ..services.users import User
from ..state import AppState

router = APIRouter(prefix="/web/v1", tags=["web"])


class _SearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=8, ge=1, le=20)


class SearchBody(_SearchBody):
    language: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}(?:-[A-Za-z]{2,4})?$", max_length=7)
    days: int | None = Field(default=None, strict=True, ge=1, le=365)


class DeepSeekSearchBody(_SearchBody):
    ori_question: str = Field(default="", max_length=2000)


class FetchBody(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    max_chars: int = Field(default=20000, ge=1000, le=60000)


@router.get("/capabilities")
async def capabilities(request: Request, user: User = Depends(current_user)) -> dict:
    return state_of(request).web.capabilities()


@router.post("/search")
async def web_search(body: SearchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    result = await state.web.search(body.query, limit=body.limit, language=body.language, days=body.days)
    state.audit.record("web.search", user_id=user.id, detail={"provider": result.provider, "results": len(result.results)})
    return result.public()


@router.post("/browse")
async def web_browse(body: FetchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    result = await state.web.browse(body.url, max_chars=body.max_chars)
    state.audit.record("web.browse", user_id=user.id, detail={"truncated": result["truncated"]})
    return result


@router.post("/deepseek/search")
async def deepseek_search(body: DeepSeekSearchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    result = await state.web.deepseek_search(body.query, limit=body.limit, ori_question=body.ori_question)
    state.audit.record("web.search", user_id=user.id, detail={"provider": result.provider, "results": len(result.results)})
    return result.public()


@router.post("/deepseek/fetch")
async def deepseek_fetch(body: FetchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    result = await state.web.deepseek_fetch(body.url, max_chars=body.max_chars)
    state.audit.record("web.fetch", user_id=user.id, detail={"truncated": result["truncated"]})
    return result


@router.get("/academic/search")
async def academic_search(
    request: Request,
    q: str = Query(min_length=1, max_length=500),
    limit: int = Query(default=10, ge=1, le=25),
    provider: str = Query(default="openalex,crossref"),
    user: User = Depends(current_user),
) -> dict:
    providers = tuple(p.strip() for p in provider.split(",") if p.strip())
    unknown = [p for p in providers if p not in {"openalex", "crossref", "europepmc", "pubmed"}]
    if unknown:
        raise ApiError("bad_provider", f"未知学术源: {','.join(unknown)}", 400)
    papers = await academic.search(q, limit, providers=providers)
    state: AppState = state_of(request)
    state.audit.record("web.academic", user_id=user.id, target=q[:120], detail={"providers": list(providers)})
    return {"query": q, "providers": list(providers), "results": [paper.public() for paper in papers]}


@router.get("/academic/{provider}")
async def academic_single(
    provider: str,
    request: Request,
    q: str = Query(min_length=1, max_length=500),
    limit: int = Query(default=10, ge=1, le=25),
    user: User = Depends(current_user),
) -> dict:
    if provider not in {"openalex", "crossref", "europepmc", "pubmed"}:
        raise ApiError("bad_provider", "未知学术源", 400)
    papers = await academic.search(q, limit, providers=(provider,))
    return {"query": q, "providers": [provider], "results": [paper.public() for paper in papers]}


@router.get("/academic/doi/{doi:path}")
async def doi_lookup(doi: str, request: Request, user: User = Depends(current_user)) -> dict:
    paper = await academic.by_doi(doi)
    if paper is None:
        return {"found": False, "paper": None}
    return {"found": paper.doi.lower() == doi.lower(), "paper": paper.public()}
