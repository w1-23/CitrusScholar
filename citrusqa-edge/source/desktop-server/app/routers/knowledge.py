"""Knowledge retrieval API. Citations always resolve back to real source text."""
from __future__ import annotations

import os
import uuid

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from ..deps import current_user, state_of
from ..errors import ApiError
from ..knowledge.citation_pdf import resolve_library_citations
from ..services.users import User
from ..state import AppState

router = APIRouter(prefix="/knowledge/v1", tags=["knowledge"])


class SearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=10, ge=1, le=30)
    filters: dict = Field(default_factory=dict)


@router.post("/search")
def search(body: SearchBody, request: Request, user: User = Depends(current_user)) -> dict:
    state: AppState = state_of(request)
    hits = state.engine.search(body.query, limit=body.limit, filters=body.filters)
    state.audit.record("knowledge.search", user_id=user.id, target=body.query[:120], detail={"hits": len(hits)})
    return {
        "request_id": "kq_" + uuid.uuid4().hex[:12],
        "corpus_version": state.engine.corpus_version(),
        "results": [hit.public() for hit in hits],
    }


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


@router.post("/citations/resolve-library")
def library_citations(body: LibraryCitationBatch, request: Request, response: Response,
                      user: User = Depends(current_user)) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    registry = getattr(state_of(request).engine, "registry", None)
    citations = [row.model_dump(include={"kind", "doi", "url"}) for row in body.citations]
    if registry is None or registry.root != registry.path.parent:
        return {"sources": [None] * len(citations)}
    sources = resolve_library_citations(registry.path, citations)
    if not any(sources):
        return {"sources": sources}
    # Enforce the same active dataset scope as the authenticated source reader.
    with registry._open() as db:
        for index, source in enumerate(sources):
            if source is not None:
                try:
                    registry._find_source(db, source["source_id"])
                except ApiError:
                    sources[index] = None
    return {"sources": sources}


def _wants_pdf(accept: str) -> bool:
    weights = {}
    for entry in accept.split(","):
        media, *params = entry.lower().split(";")
        media = media.strip()
        if media not in {"application/pdf", "application/json"}:
            continue
        quality = 1.0
        for parameter in params:
            key, _, value = parameter.strip().partition("=")
            if key == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
                break
        if 0.0 <= quality <= 1.0:
            weights[media] = max(weights.get(media, 0.0), quality)
    pdf = weights.get("application/pdf", 0.0)
    return pdf > 0 and pdf >= weights.get("application/json", 0.0)


@router.get("/sources/{source_id}")
def source(source_id: str, request: Request, response: Response, user: User = Depends(current_user)):
    engine = state_of(request).engine
    if _wants_pdf(request.headers.get("accept", "")):
        pdf = pdf_response(engine, source_id)
        pdf.headers["Vary"] = "Accept"
        return pdf
    response.headers["Vary"] = "Accept"
    response.headers["Cache-Control"] = "private, no-store"
    return engine.source_document(source_id)


@router.get("/sources/{source_id}/chunks/{chunk_id}")
def chunk(source_id: str, chunk_id: str, request: Request, response: Response,
          user: User = Depends(current_user)) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return state_of(request).engine.chunk_context(source_id, chunk_id)


def pdf_response(engine, source_id: str) -> StreamingResponse:
    stream = engine.source_pdf(source_id)

    def chunks():
        with stream:
            yield from iter(lambda: stream.read(256 * 1024), b"")

    return StreamingResponse(chunks(), media_type="application/pdf", headers={
        "Content-Length": str(os.fstat(stream.fileno()).st_size),
        "Content-Disposition": 'inline; filename="document.pdf"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
    }, background=BackgroundTask(stream.close))


@router.get("/sources/{source_id}/pdf")
def source_pdf(source_id: str, request: Request, user: User = Depends(current_user)) -> StreamingResponse:
    return pdf_response(state_of(request).engine, source_id)


@router.get("/health")
def health(request: Request, user: User = Depends(current_user)) -> dict:
    return state_of(request).engine.health()
