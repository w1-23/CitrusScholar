"""RAGFlow HTTP client (official API surface only).

Endpoints verified against upstream `sdk/python/ragflow_sdk`:
  POST /api/v1/datasets
  POST /api/v1/datasets/{dataset_id}/documents        (multipart upload)
  POST /api/v1/datasets/{dataset_id}/chunks           (trigger parse)
  GET  /api/v1/datasets/{dataset_id}/documents
  GET  /api/v1/datasets/{dataset_id}/documents/{doc_id}/chunks
  POST /api/v1/retrieval
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from ..errors import ApiError


@dataclass(frozen=True, slots=True)
class RagflowChunk:
    id: str
    content: str
    document_id: str
    document_name: str
    similarity: float
    positions: list
    dataset_id: str
    reported_similarity: bool = True


class RagflowError(RuntimeError):
    pass


class RagflowClient:
    def __init__(self, base: str, api_key: str, *, timeout: float = 120.0, private: bool = False):
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.private = private

    @property
    def configured(self) -> bool:
        return bool(self.base and self.api_key)

    def _headers(self) -> dict:
        if not self.api_key:
            raise ApiError("ragflow_unconfigured", "RAGFlow 未配置 API Key", 503)
        return {"Authorization": f"Bearer {self.api_key}", "User-Agent": "CitrusScholar-V3/3.1"}

    def request(self, method: str, path: str, *, json: dict | None = None, params: dict | None = None,
                files: list | None = None, data: dict | None = None, timeout: float | None = None) -> dict:
        url = f"{self.base}/api/v1{path}"
        try:
            with httpx.Client(timeout=timeout or self.timeout, trust_env=not self.private) as client:
                response = client.request(
                    method, url, json=json, params=params, files=files, data=data, headers=self._headers()
                )
        except httpx.HTTPError as exc:
            detail = {} if self.private else {"reason": str(exc)[:200]}
            raise ApiError("ragflow_unreachable", "RAGFlow 服务不可达", 503, detail=detail) from exc
        if response.status_code >= 500:
            raise ApiError("ragflow_error", "RAGFlow 服务错误", 503, detail={"status": response.status_code})
        try:
            payload = response.json()
        except ValueError:
            raise ApiError("ragflow_error", "RAGFlow 返回非 JSON", 503, detail={"status": response.status_code})
        if response.status_code >= 400 or payload.get("code") not in (0, None):
            message = "RAGFlow 调用失败"
            if not self.private:
                message = f"{message}: {str(payload.get('message') or '')[:160] or response.status_code}"
            raise ApiError(
                "ragflow_error",
                message,
                502,
                detail={"status": response.status_code, "code": payload.get("code")},
            )
        return payload

    # ------------------------------------------------------------- datasets
    def list_datasets(self, page_size: int = 30) -> list[dict]:
        data = self.request("GET", "/datasets", params={"page": 1, "page_size": page_size}).get("data") or []
        return data if isinstance(data, list) else data.get("datasets", [])

    def find_dataset(self, name: str) -> dict | None:
        for item in self.list_datasets(page_size=200):
            if item.get("name") == name:
                return item
        return None

    def create_dataset(self, name: str, *, description: str = "", embedding_model: str = "",
                       chunk_method: str = "naive") -> dict:
        body = {"name": name, "description": description, "chunk_method": chunk_method}
        if embedding_model:
            body["embedding_model"] = embedding_model
        payload = self.request("POST", "/datasets", json=body)
        return payload.get("data") or {}

    def dataset(self, dataset_id: str) -> dict:
        # v0.20.5 has no GET /datasets/{id}; list with an id filter instead.
        payload = self.request("GET", "/datasets", params={"id": dataset_id, "page": 1, "page_size": 1})
        data = payload.get("data") or []
        if isinstance(data, list) and data:
            return data[0]
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------ documents
    def upload(self, dataset_id: str, path: Path, display_name: str | None = None) -> dict:
        with path.open("rb") as handle:
            payload = self.request(
                "POST",
                f"/datasets/{dataset_id}/documents",
                files=[("file", (display_name or path.name, handle, "text/markdown"))],
                timeout=300,
            )
        items = payload.get("data") or []
        if isinstance(items, dict):
            items = [items]
        return items[0] if items else {}

    def list_documents(self, dataset_id: str, page: int = 1, page_size: int = 100) -> list[dict]:
        payload = self.request(
            "GET",
            f"/datasets/{dataset_id}/documents",
            params={"page": page, "page_size": page_size, "orderby": "create_time", "desc": False},
        )
        data = payload.get("data") or {}
        return data.get("docs") or data.get("documents") or []

    def all_documents(self, dataset_id: str) -> list[dict]:
        out: list[dict] = []
        page = 1
        while True:
            batch = self.list_documents(dataset_id, page=page, page_size=100)
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return out

    def parse(self, dataset_id: str, document_ids: list[str]) -> None:
        if document_ids:
            self.request("POST", f"/datasets/{dataset_id}/chunks", json={"document_ids": document_ids}, timeout=300)

    def wait_parsed(self, dataset_id: str, document_ids: set[str], *, timeout: float = 3600,
                    interval: float = 5.0, log=print) -> dict[str, dict]:
        """Poll until every document leaves RUNNING/UNSTART, or timeout."""
        deadline = time.time() + timeout
        remaining = set(document_ids)
        final: dict[str, dict] = {}
        while remaining and time.time() < deadline:
            docs = {doc.get("id"): doc for doc in self.all_documents(dataset_id)}
            for doc_id in list(remaining):
                doc = docs.get(doc_id)
                progress = float(doc.get("progress") or 0) if doc else 0
                status = (doc.get("run") or doc.get("status") or "") if doc else ""
                if not doc:
                    continue
                if status in {"DONE", "FAIL", "CANCEL"} or progress >= 1.0:
                    final[doc_id] = doc
                    remaining.discard(doc_id)
            if remaining:
                log(f"parsing: {len(remaining)} documents pending")
                time.sleep(interval)
        for doc_id in remaining:
            final[doc_id] = {"id": doc_id, "run": "TIMEOUT", "progress": 0}
        return final

    def chunks(self, dataset_id: str, document_id: str, page_size: int = 200) -> list[dict]:
        payload = self.request(
            "GET",
            f"/datasets/{dataset_id}/documents/{document_id}/chunks",
            params={"page": 1, "page_size": page_size},
        )
        data = payload.get("data") or {}
        return data.get("chunks") or []

    # ------------------------------------------------------------ retrieval
    @staticmethod
    def _similarity(item: dict) -> float:
        value = item.get("similarity")
        try:
            return float(value or 0.0)
        except (TypeError, ValueError, OverflowError):
            return math.nan

    def retrieve(self, question: str, *, dataset_ids: list[str], page_size: int = 10,
                 similarity_threshold: float = 0.2, vector_similarity_weight: float = 0.3,
                 rerank_id: str | None = None, keyword: bool = False,
                 cross_languages: list[str] | None = None, use_kg: bool | None = None,
                 document_ids: list[str] | None = None,
                 rerank_candidates_count: int | None = None) -> list[RagflowChunk]:
        if document_ids is not None and not document_ids:
            return []
        max_page_size = 48 if rerank_candidates_count is not None else 30
        body = {
            "question": question,
            "dataset_ids": dataset_ids,
            "page": 1,
            "page_size": max(1, min(page_size, max_page_size)),
            "similarity_threshold": similarity_threshold,
            "vector_similarity_weight": vector_similarity_weight,
            "top_k": 1024,
            "keyword": keyword,
            "cross_languages": cross_languages,
            "rerank_id": rerank_id,
        }
        if document_ids is not None:
            body["document_ids"] = document_ids
        if use_kg is not None:
            body["use_kg"] = use_kg
        if rerank_candidates_count is not None:
            body["rerank_candidates_count"] = rerank_candidates_count
        payload = self.request("POST", "/retrieval", json=body, timeout=180)
        chunks = ((payload.get("data") or {}).get("chunks")) or []
        return [
            RagflowChunk(
                id=str(item.get("id", "")),
                content=str(item.get("content") or item.get("content_with_weight") or ""),
                document_id=str(item.get("document_id", "")),
                document_name=str(item.get("document_name") or item.get("document_keyword") or ""),
                similarity=self._similarity(item),
                positions=item.get("positions") or [],
                dataset_id=str(item.get("dataset_id") or item.get("kb_id") or ""),
                reported_similarity=type(item.get("similarity")) in (int, float),
            )
            for item in chunks
        ]

    def health(self) -> dict:
        if not self.configured:
            return {"status": "unconfigured", "reason": "missing RAGFLOW_API_KEY"}
        started = time.time()
        try:
            datasets = self.list_datasets(page_size=1)
            return {"status": "ok", "base": self.base, "datasets": len(datasets),
                    "latency_ms": int((time.time() - started) * 1000)}
        except ApiError as exc:
            return {"status": "error", "base": self.base, "reason": exc.detail.get("reason") or exc.detail}
