"""Knowledge retrieval API. Citations always resolve back to real source text."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..deps import current_user, state_of
from ..services.users import User
from ..state import AppState

router = APIRouter(prefix="/knowledge/v1", tags=["knowledge"])


class SearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=8, ge=1, le=30)
    filters: dict = Field(default_factory=dict)


@router.post("/search")
def search(body: SearchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    hits = state.engine.search(body.query, limit=body.limit, filters=body.filters)
    state.audit.record("knowledge.search", user_id=user.id, target=body.query[:120], detail={"hits": len(hits)})
    return {
        "request_id": "kq_" + uuid.uuid4().hex[:12],
        "corpus_version": state.engine.health().get("corpus_version", ""),
        "results": [hit.public() for hit in hits],
    }


@router.get("/sources/{source_id}")
def source(source_id: str, request: Request, user: User = Depends(current_user)) -> dict:
    return state_of(request).engine.source_document(source_id)


@router.get("/sources/{source_id}/chunks/{chunk_id}")
def chunk(source_id: str, chunk_id: str, request: Request, user: User = Depends(current_user)) -> dict:
    return state_of(request).engine.chunk_context(source_id, chunk_id)


@router.get("/health")
def health(request: Request, user: User = Depends(current_user)) -> dict:
    return state_of(request).engine.health()
