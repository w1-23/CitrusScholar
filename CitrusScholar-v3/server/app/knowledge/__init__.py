"""Knowledge subsystem: RAGFlow retrieval plus authorized citation mapping."""

from .engine import RagflowEngine, SearchHit, get_engine
from .mapping import CorpusMap, source_id_for
from .ragflow import RagflowClient

__all__ = ["RagflowEngine", "SearchHit", "get_engine", "CorpusMap", "source_id_for", "RagflowClient"]
