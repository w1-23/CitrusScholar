"""Knowledge engine: RAGFlow only.

RAGFlow performs parsing, chunking, embedding, hybrid retrieval and reranking.
This module adds exactly two things on top of the official API:
  * authorized corpus mapping (document_id -> original Markdown path), and
  * precise citation offsets inside that original Markdown.

There is no second retrieval engine and no automatic fallback. When RAGFlow is
unconfigured or unreachable the API returns 503 and says so.
"""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import Protocol

from ..config import Settings
from ..errors import ApiError
from .hit import SearchHit
from .mapping import CorpusMap, source_id_for
from .ragflow import RagflowClient
from .registry import CORPUS_VERSION, EXACT_FIELDS, PaperRegistry
from .task_a import task_health, task_search

_WS = re.compile(r"\s+")
_DOI = re.compile(r"\bdoi:\s*(10\.\d{4,9}/\S+)", re.IGNORECASE)
_DATASET_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


class KnowledgeEngine(Protocol):
    def search(self, query: str, *, limit: int = 8, filters: dict | None = None,
               require_mapped: bool = False) -> list[SearchHit]: ...
    def source_document(self, source_id: str) -> dict: ...
    def chunk_context(self, source_id: str, chunk_id: str, *, include_markdown: bool = False) -> dict: ...
    def source_pdf(self, source_id: str): ...
    def corpus_version(self) -> str: ...
    def health(self) -> dict: ...


class RagflowEngine:
    def __init__(self, settings: Settings):
        self._settings = settings
        self.registry = None
        if settings.paper_task_a_registry:
            root = settings.paper_task_a_asset_root
            self.registry = PaperRegistry(settings.paper_task_a_registry, settings.paper_task_a_ragflow_datasets, root=root)
        self.task_client = RagflowClient(settings.paper_task_a_ragflow_base, settings.paper_task_a_ragflow_key,
                                         private=True)
        self.client = RagflowClient(settings.ragflow_base, settings.ragflow_key)
        self.map = CorpusMap(settings.ragflow_map_db)
        self.corpus_root = Path(settings.corpus_dir)
        self._dataset_id = settings.ragflow_dataset
        self._dataset_checked = bool(self._dataset_id)
        self._chunk_cache: dict[str, tuple[float, list[dict]]] = {}
        self._file_cache: dict[str, tuple[float, str]] = {}

    # --------------------------------------------------------------- helpers
    def dataset_id(self) -> str:
        if self._dataset_id:
            return self._dataset_id
        if self._dataset_checked:
            raise ApiError("ragflow_dataset_missing", "RAGFlow 数据集尚未建立", 503)
        found = self.client.find_dataset("CitrusScholar")
        self._dataset_checked = True
        if not found:
            raise ApiError("ragflow_dataset_missing", "RAGFlow 中还没有 CitrusScholar 数据集", 503)
        self._dataset_id = str(found["id"])
        return self._dataset_id

    def _markdown(self, relative_path: str) -> str:
        cached = self._file_cache.get(relative_path)
        if cached and time.time() - cached[0] < 300:
            return cached[1]
        try:
            path = (self.corpus_root / relative_path).resolve()
            path.relative_to(self.corpus_root.resolve())
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            raise ApiError("source_unreadable", "原始 Markdown 不可读", 503)
        self._file_cache[relative_path] = (time.time(), text)
        if len(self._file_cache) > 64:
            self._file_cache.pop(next(iter(self._file_cache)))
        return text

    @staticmethod
    def _locate(text: str, chunk: str) -> tuple[int, int, bool]:
        """Find the chunk in the original Markdown, whitespace-insensitively.

        RAGFlow joins lines and adds headers, so exact matching alone loses most
        anchors. We normalise runs of whitespace to a single space and keep a map
        back to the original offsets.
        """
        chunk = (chunk or "").strip()
        if not chunk or not text:
            return 0, 0, False
        index = text.find(chunk)
        if index >= 0:
            return index, index + len(chunk), True

        norm_chars: list[str] = []
        offsets: list[int] = []
        previous_space = False
        for position, char in enumerate(text):
            if char.isspace():
                if previous_space or not norm_chars:
                    continue
                norm_chars.append(" ")
                offsets.append(position)
                previous_space = True
            else:
                norm_chars.append(char)
                offsets.append(position)
                previous_space = False
        normalized = "".join(norm_chars)
        needle = " ".join(chunk.split())
        found = normalized.find(needle)
        prefix_only = False
        if found < 0 and len(needle) > 80:
            found = normalized.find(needle[:80])
            prefix_only = found >= 0
            if prefix_only:
                needle = needle[:80]
        if found < 0:
            return 0, 0, False
        start = offsets[found]
        if prefix_only:
            end = min(start + len(chunk), len(text))
        else:
            last = min(found + len(needle) - 1, len(offsets) - 1)
            end = offsets[last] + 1
        return start, end, True

    def _document_chunks(self, doc_id: str) -> list[dict]:
        cached = self._chunk_cache.get(doc_id)
        if cached and time.time() - cached[0] < 300:
            return cached[1]
        chunks = self.client.chunks(self.dataset_id(), doc_id)
        self._chunk_cache[doc_id] = (time.time(), chunks)
        if len(self._chunk_cache) > 256:
            self._chunk_cache.pop(next(iter(self._chunk_cache)))
        return chunks

    # ---------------------------------------------------------------- search
    def search(self, query: str, *, limit: int = 8, filters: dict | None = None,
               require_mapped: bool = False) -> list[SearchHit]:
        query = (query or "").strip()
        if not query:
            raise ApiError("empty_query", "检索内容不能为空", 400)
        limit = max(1, min(int(limit), 30))
        filters = filters or {}
        if self.registry is not None:
            return task_search(self.registry, self.task_client, query, limit, filters)
        if EXACT_FIELDS.intersection(filters):
            raise ApiError("exact_filters_unavailable", "精确文献筛选暂不可用", 503)
        dataset = self.dataset_id()
        chunks = self.client.retrieve(
            query,
            dataset_ids=[dataset],
            # Several top chunks can belong to the same paper.
            page_size=min(limit * 3, 30),
            rerank_id=(filters.get("rerank_id") or None),
            keyword=bool(filters.get("keyword", False)),
            cross_languages=filters.get("cross_languages") or None,
            similarity_threshold=float(filters.get("similarity_threshold", 0.2)),
            vector_similarity_weight=float(filters.get("vector_similarity_weight", 0.9)),
        )
        hits: list[SearchHit] = []
        seen_sources: set[str] = set()
        for chunk in chunks:
            if require_mapped and (chunk.dataset_id != dataset or not math.isfinite(chunk.similarity)):
                continue
            meta = self.map.by_doc(chunk.document_id)
            if require_mapped and (not meta or not _DATASET_ID.fullmatch(chunk.id)):
                continue
            relative = meta["relative_path"] if meta else chunk.document_name
            title = (meta or {}).get("title") or chunk.document_name or "知识库文献"
            source_id = (meta or {}).get("source_id") or source_id_for(relative or chunk.document_id)
            if source_id in seen_sources:
                continue
            seen_sources.add(source_id)
            char_start = char_end = 0
            located = False
            if relative:
                try:
                    text = self._markdown(relative)
                    char_start, char_end, located = self._locate(text, chunk.content)
                except ApiError:
                    located = False
            hits.append(
                SearchHit(
                    citation_id="cite_" + (chunk.id or source_id_for(relative or chunk.document_id))[:24],
                    source_id=source_id,
                    source_version="ragflow:" + dataset[:8],
                    chunk_id=chunk.id,
                    title=title,
                    authors=[],
                    year=(meta or {}).get("year"),
                    doi=(meta or {}).get("doi") or "",
                    section="",
                    text=chunk.content,
                    score=chunk.similarity,
                    char_start=char_start,
                    char_end=char_end,
                    located=located,
                    source_type="core",
                )
            )
            if len(hits) >= limit:
                break
        hits.extend(self._metadata_hits(dataset, query, max(2, limit // 2), filters))
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits[:limit]

    def _metadata_hits(self, core_dataset: str, query: str, limit: int, filters: dict) -> list[SearchHit]:
        dataset = self._settings.ragflow_metadata_dataset
        if not _DATASET_ID.fullmatch(dataset) or dataset in {core_dataset, self._settings.ragflow_evolved_dataset}:
            return []
        try:
            chunks = self.client.retrieve(
                query,
                dataset_ids=[dataset],
                page_size=limit,
                similarity_threshold=float(filters.get("metadata_similarity_threshold", 0.25)),
                vector_similarity_weight=float(filters.get("vector_similarity_weight", 0.9)),
            )
        except ApiError:
            return []
        hits = []
        for chunk in chunks:
            if (chunk.dataset_id != dataset or not _DATASET_ID.fullmatch(chunk.document_id)
                    or not _DATASET_ID.fullmatch(chunk.id) or not math.isfinite(chunk.similarity)):
                continue
            text = chunk.content
            title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), "")
            match = _DOI.search("\n".join(text.splitlines()[:6]))
            hits.append(SearchHit(
                citation_id="cite_" + chunk.id[:24],
                source_id="meta_" + chunk.document_id,
                source_version="metadata",
                chunk_id=chunk.id,
                title=title or chunk.document_name or "书目记录",
                authors=[], year=None, doi=match.group(1).rstrip(".") if match else "",
                section="metadata", text=text[:600], score=chunk.similarity,
                char_start=0, char_end=0, located=False, source_type="metadata",
            ))
        return hits

    def corpus_version(self) -> str:
        return CORPUS_VERSION if self.registry is not None else self.map.meta("corpus_version", "")

    # ---------------------------------------------------------------- source
    def _resolve(self, source_id: str) -> tuple[dict, str]:
        meta = self.map.by_source(source_id)
        if not meta:
            raise ApiError("source_unknown", "未找到该文献", 404)
        return meta, self._markdown(meta["relative_path"])

    def source_pdf(self, source_id: str):
        if self.registry is None or not source_id.startswith("doc_a_"):
            raise ApiError("pdf_unavailable", "没有已核验的 PDF", 404)
        return self.registry.open_pdf(source_id)

    def source_document(self, source_id: str) -> dict:
        if source_id.startswith("doc_a_"):
            if self.registry is None:
                raise ApiError("source_unknown", "未找到该文献", 404)
            return self.registry.source(source_id)
        meta, text = self._resolve(source_id)
        try:
            chunks = self._document_chunks(meta["doc_id"])
        except ApiError:
            chunks = []
        return {
            "source_id": source_id,
            "source_version": "ragflow",
            "title": meta["title"],
            "authors": [],
            "year": meta["year"],
            "doi": meta["doi"],
            "license": "",
            "markdown": text,
            "chunks": [
                {"chunk_id": c.get("id", ""), "section": "", "char_start": 0, "char_end": 0}
                for c in chunks
            ],
        }

    def chunk_context(self, source_id: str, chunk_id: str, *, include_markdown: bool = False) -> dict:
        if source_id.startswith("doc_a_"):
            if self.registry is None:
                raise ApiError("source_unknown", "未找到该文献", 404)
            return self.registry.source(source_id, chunk_id, include_markdown=include_markdown)
        meta, text = self._resolve(source_id)
        chunks = self._document_chunks(meta["doc_id"])
        target = next((c for c in chunks if str(c.get("id")) == chunk_id), None)
        if target is None:
            raise ApiError("chunk_unknown", "未找到该片段", 404)
        content = str(target.get("content") or "")
        start, end, located = self._locate(text, content)
        if located:
            window_start = max(start - 600, 0)
            window_end = min(end + 600, len(text))
            highlight_start = start - window_start
            highlight_end = end - window_start
            context = text[window_start:window_end]
        else:
            context = content
            highlight_start, highlight_end = 0, len(content)
        return {
            "source_id": source_id,
            "chunk_id": chunk_id,
            "section": "",
            "char_start": start,
            "char_end": end,
            "located": located,
            "text": content,
            "highlight_start": highlight_start,
            "highlight_end": highlight_end,
            "context": context,
        }

    # ---------------------------------------------------------------- health
    def health(self) -> dict:
        if self.registry is not None:
            return task_health(self.registry, self.task_client)
        base = self.client.health()
        stats = {"documents": 0, "chunks": 0, "dataset": self._dataset_id or ""}
        dataset_error = ""
        if base.get("status") == "ok":
            try:
                dataset = self.dataset_id()
                info = self.client.dataset(dataset)
                stats = {
                    "dataset": dataset,
                    "documents": int(info.get("document_count") or 0),
                    "chunks": int(info.get("chunk_count") or 0),
                }
            except ApiError as exc:
                dataset_error = exc.code
        return {
            "engine": "ragflow",
            "ragflow": base,
            "dataset": stats,
            "dataset_error": dataset_error,
            "mapping": self.map.counts(),
            "corpus_version": self.corpus_version(),
            "checked_at": int(time.time()),
        }


def get_engine(settings: Settings) -> KnowledgeEngine:
    cached = getattr(get_engine, "_cache", None)
    key = (settings.ragflow_base, settings.ragflow_dataset, settings.ragflow_metadata_dataset,
           settings.ragflow_evolved_dataset, str(settings.ragflow_map_db), settings.paper_task_a_registry,
           settings.paper_task_a_ragflow_base, settings.paper_task_a_ragflow_key, settings.paper_task_a_ragflow_datasets,
           settings.paper_task_a_asset_root)
    if cached is None:
        cached = {}
        setattr(get_engine, "_cache", cached)
    engine = cached.get(key)
    if engine is None:
        engine = RagflowEngine(settings)
        cached[key] = engine
    return engine
