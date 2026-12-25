"""Typed read client for the loopback Desktop corpus service."""
from __future__ import annotations

from typing import Literal

import httpx
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from ..errors import ApiError, unavailable

_BASE_URL = "http://127.0.0.1:8083/internal/knowledge/v1/"
SourceType = Literal["core", "evolved", "metadata"]


class RegistryFields(BaseModel):
    work_id: str | None = None
    version_id: str | None = None
    library: Literal["core", "supplement"] | None = None
    offset_unit: Literal["codepoint"] | None = None
    pdf_available: bool | None = None


class AnchorFields(RegistryFields):
    section_path: list[str] | None = None
    page_start: int | None = None
    page_end: int | None = None
    anchor_status: Literal["exact", "section_only", "unlocated"] | None = None
    canonical: bool = False


class Citation(AnchorFields):
    citation_id: str
    source_id: str
    source_version: str
    chunk_id: str
    title: str
    authors: list[str]
    year: int | None
    doi: str
    section: str
    text: str
    score: float
    char_start: int
    char_end: int
    located: bool
    source_type: SourceType
    kind: Literal["library"] = "library"
    score_type: Literal["ragflow_similarity"] | None = None


class SearchResult(BaseModel):
    request_id: str
    corpus_version: str
    results: list[Citation]


class SourceChunk(AnchorFields):
    chunk_id: str
    section: str
    char_start: int
    char_end: int
    located: bool = False


class SourceContext(SourceChunk):
    source_id: str
    source_type: SourceType
    text: str
    context: str
    located: bool
    highlight_start: int
    highlight_end: int
    source_version: str | None = None
    markdown: str | None = None


class SourceDocument(RegistryFields):
    source_id: str
    source_type: SourceType
    source_version: str
    title: str
    doi: str
    authors: list[str]
    year: int | None
    license: str
    markdown: str
    chunks: list[SourceChunk]


class KnowledgeReadClient:
    def __init__(self, token: str):
        self._token = token

    @property
    def configured(self) -> bool:
        return len(self._token) >= 32

    async def health(self) -> dict:
        if not self.configured:
            return {"status": "unconfigured"}
        try:
            await self._request("GET", "health", timeout=3.0)
        except ApiError:
            return {"status": "unavailable"}
        return {"status": "ok"}

    async def _request(self, method: str, path: str, *, user_id="", body=None, timeout=195.0):
        if not self.configured:
            raise unavailable("知识库尚未配置", "knowledge_unconfigured")
        headers = {"X-Citrus-Knowledge-Token": self._token}
        if user_id:
            headers["X-Citrus-User-Id"] = user_id
        try:
            async with httpx.AsyncClient(base_url=_BASE_URL, timeout=timeout, trust_env=False) as client:
                response = await client.request(method, path, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise unavailable("知识库暂时不可用", "knowledge_unavailable") from exc
        if response.status_code == 404 and path.startswith("sources/"):
            raise ApiError("source_unknown", "未找到该文献或片段", 404)
        if response.status_code == 429:
            raise ApiError("knowledge_rate_limited", "知识访问过于频繁", 429)
        if response.status_code != 200:
            raise unavailable("知识库暂时不可用", "knowledge_unavailable")
        try:
            return response.json()
        except ValueError as exc:
            raise unavailable("知识库返回异常", "knowledge_error") from exc

    async def search(self, user_id: str, query: str, limit: int, *, library: str | None = None,
                     filters: dict[str, str] | None = None) -> SearchResult:
        body: dict = {"query": query, "limit": limit}
        if library is not None:
            body["library"] = library
        if filters:
            body["filters"] = filters
        payload = await self._request("POST", "search", user_id=user_id, body=body)
        try:
            return SearchResult.model_validate(payload)
        except ValidationError as exc:
            raise unavailable("知识库返回异常", "knowledge_error") from exc

    async def source(self, user_id: str, source_id: str, chunk_id: str | None = None,
                     *, include_markdown: bool = False) -> SourceDocument | SourceContext:
        path = f"sources/{source_id}"
        if chunk_id is not None:
            path += f"/chunks/{chunk_id}"
        if include_markdown and chunk_id is not None:
            path += "?include_markdown=true"
        payload = await self._request("GET", path, user_id=user_id, timeout=125.0)
        model = SourceContext if chunk_id is not None else SourceDocument
        try:
            return model.model_validate(payload)
        except ValidationError as exc:
            raise unavailable("知识库返回异常", "knowledge_error") from exc

    async def pdf(self, user_id: str, source_id: str) -> StreamingResponse:
        if not self.configured:
            raise unavailable("知识库尚未配置", "knowledge_unconfigured")
        headers = {"X-Citrus-Knowledge-Token": self._token, "X-Citrus-User-Id": user_id}
        client = httpx.AsyncClient(base_url=_BASE_URL, timeout=125.0, trust_env=False)
        response = None

        async def close() -> None:
            try:
                if response is not None:
                    await response.aclose()
            finally:
                await client.aclose()

        try:
            req = client.build_request("GET", f"sources/{source_id}/pdf", headers=headers)
            response = await client.send(req, stream=True)
            if response.status_code == 404:
                raise ApiError("pdf_unavailable", "没有已核验的 PDF", 404)
            if response.status_code != 200 or response.headers.get("content-type") != "application/pdf":
                raise unavailable("已登记的 PDF 暂不可用", "pdf_unavailable")
        except httpx.HTTPError as exc:
            await close()
            raise unavailable("知识库暂时不可用", "knowledge_unavailable") from exc
        except BaseException:
            await close()
            raise

        return StreamingResponse(response.aiter_bytes(), media_type="application/pdf", headers={
            "Content-Disposition": 'inline; filename="document.pdf"',
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
        }, background=BackgroundTask(close))
