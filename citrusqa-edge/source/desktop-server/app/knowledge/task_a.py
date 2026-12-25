"""Task A search joins RAGFlow scores to registered evidence."""
from __future__ import annotations

import math
import time

from ..errors import ApiError
from .hit import SearchHit
from .mapping import source_id_for
from .ragflow import RagflowClient
from .registry import CORPUS_VERSION, PaperRegistry


def task_search(registry: PaperRegistry, client: RagflowClient, query: str, limit: int, filters: dict) -> list[SearchHit]:
    dataset_ids = registry.selected_datasets(filters.get("library"))
    allowed = registry.scoped_documents(dataset_ids, filters)
    if allowed is not None and not allowed:
        return []
    document_ids = sorted({doc_id for _, doc_id in allowed}) if allowed is not None else None
    # Cap the candidate page at the conservative retrieval budget.
    page_size = max(1, min(limit * 4, 40))
    candidates = max(60, 2 * page_size)
    chunks = client.retrieve(
        query, dataset_ids=list(dataset_ids), page_size=page_size, rerank_candidates_count=candidates,
        similarity_threshold=float(filters.get("similarity_threshold", 0.2)),
        vector_similarity_weight=float(filters.get("vector_similarity_weight", 0.9)),
        rerank_id=filters.get("rerank_id") or None, keyword=bool(filters.get("keyword", False)),
        cross_languages=filters.get("cross_languages") or None, use_kg=False, document_ids=document_ids,
    )
    eligible = [chunk for chunk in chunks if chunk.reported_similarity and math.isfinite(chunk.similarity)
                and (allowed is None or (chunk.dataset_id, chunk.document_id) in allowed)]
    hits = []
    seen = set()
    for chunk, row in registry.search_records(dataset_ids, eligible):
        if row["source_id"] in seen:
            continue
        try:
            evidence = registry.search_evidence(row)
        except ApiError as exc:
            if exc.code != "source_unreadable":
                raise
            continue
        seen.add(row["source_id"])
        citation_id = source_id_for(f"{chunk.dataset_id}/{chunk.document_id}/{chunk.id}").removeprefix("doc_")
        hits.append(SearchHit(
            citation_id="cite_" + citation_id, source_id=evidence["source_id"],
            source_version=evidence["source_version"], chunk_id=chunk.id,
            title=evidence["title"], authors=evidence["authors"], year=evidence["year"], doi=evidence["doi"],
            section=evidence["section"], text=evidence["text"], score=chunk.similarity,
            char_start=evidence["char_start"], char_end=evidence["char_end"], located=evidence["located"],
            source_type=evidence["source_type"], registry_evidence={**evidence, "score": chunk.similarity},
        ))
        if len(hits) == limit:
            break
    return hits

def task_health(registry: PaperRegistry, client: RagflowClient) -> dict:
    base = client.health()
    # Public health reports upstream readiness with registered counts and IDs only.
    base = {key: value for key, value in base.items() if key in {"status", "latency_ms"}}
    stats = {"dataset": "", "documents": 0, "chunks": 0, "libraries": []}
    error = ""
    if base.get("status") == "ok":
        try:
            for dataset in registry.selected_datasets():
                info = client.dataset(dataset)
                stats["libraries"].append(dataset)
                stats["documents"] += int(info.get("document_count") or 0)
                stats["chunks"] += int(info.get("chunk_count") or 0)
        except ApiError as exc:
            error = exc.code
    return {"engine": "ragflow", "ragflow": base, "dataset": stats, "dataset_error": error,
            "mapping": {}, "corpus_version": CORPUS_VERSION, "checked_at": int(time.time())}
