"""Web search, page fetch and academic metadata endpoints."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request

from ..services.corpus_candidates import record_candidates
from pydantic import BaseModel, Field

from ..deps import current_user, state_of
from ..services import academic
from ..services.users import User
from ..state import AppState
from .research_models import FetchBody, LegacyFetchBody, SearchBody

router = APIRouter(prefix="/web/v1", tags=["web"])


class _SearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=8, ge=1, le=20)


class DeepSeekSearchBody(_SearchBody):
    ori_question: str = Field(default="", max_length=2000)


@router.get("/capabilities")
async def capabilities(request: Request, user: User = Depends(current_user)) -> dict:
    return state_of(request).web.capabilities()


@router.post("/search")
async def web_search(body: SearchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    result = await state.web.research.web(f"desktop:{user.id}", **body.model_dump())
    state.audit.record("web.search", user_id=user.id, detail={"provider": result["provider"], "results": result["returned"]})
    return result


@router.post("/browse")
async def web_browse(body: FetchBody, request: Request, background: BackgroundTasks,
                     user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    result = await state.web.browse(scope=f"desktop:{user.id}", **body.model_dump())
    state.audit.record("web.browse", user_id=user.id, detail={"truncated": result["truncated"]})
    if result.get('markdown') and not result.get('truncated'):
        background.add_task(record_candidates, result, read=True)
    return result


@router.post("/deepseek/search")
async def deepseek_search(body: DeepSeekSearchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    result = await state.web.deepseek_search(body.query, limit=body.limit, ori_question=body.ori_question)
    state.audit.record("web.search", user_id=user.id, detail={"provider": result.provider, "results": len(result.results)})
    return result.public()


@router.post("/deepseek/fetch")
async def deepseek_fetch(body: LegacyFetchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    result = await state.web.deepseek_fetch(body.url, max_chars=body.max_chars)
    state.audit.record("web.fetch", user_id=user.id, detail={"truncated": result["truncated"]})
    return result


@router.get("/academic/search")
async def academic_search(
    request: Request,
    background: BackgroundTasks,
    q: str | None = Query(default=None, min_length=1, max_length=500),
    limit: int | None = Query(default=None, ge=1, le=25),
    provider: str | None = Query(default=None),
    per_source: int | None = Query(default=None, ge=1, le=25),
    page_size: int | None = Query(default=None, ge=1, le=25),
    cursor: str | None = Query(default=None, min_length=1, max_length=100),
    user: User = Depends(current_user),
) -> dict:
    state = state_of(request)
    result = await state.web.research.papers(f"desktop:{user.id}", query=q, limit=limit, providers=provider,
                                             per_source=per_source, page_size=page_size, cursor=cursor)
    state.audit.record("web.academic", user_id=user.id, target=result["query"][:120], detail={"providers": result["providers"]})
    background.add_task(record_candidates, result)
    return result


@router.get("/academic/{provider}")
async def academic_single(
    provider: str,
    request: Request,
    q: str = Query(min_length=1, max_length=500),
    limit: int = Query(default=10, ge=1, le=25),
    user: User = Depends(current_user),
) -> dict:
    result = await state_of(request).web.research.papers(f"desktop:{user.id}", query=q, providers=provider,
                                                       per_source=limit, page_size=limit)
    return {"query": q, "providers": result["providers"], "results": result["results"]}


@router.get("/academic/doi/{doi:path}")
async def doi_lookup(doi: str, request: Request, user: User = Depends(current_user)) -> dict:
    paper = await academic.by_doi(doi)
    if paper is None:
        return {"found": False, "paper": None}
    return {"found": paper.doi.lower() == doi.lower(), "paper": paper.public()}
