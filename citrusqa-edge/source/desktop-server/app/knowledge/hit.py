"""Public citation payload shared by legacy and registered retrieval."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SearchHit:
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
    source_type: str = "knowledge"
    registry_evidence: dict | None = None

    def public(self) -> dict:
        return {
            "citation_id": self.citation_id,
            "source_id": self.source_id,
            "source_version": self.source_version,
            "chunk_id": self.chunk_id,
            "title": self.title,
            "authors": self.authors,
            "year": self.year,
            "doi": self.doi,
            "section": self.section,
            "text": self.text,
            "score": round(self.score, 6),
            "char_start": self.char_start,
            "char_end": self.char_end,
            "located": self.located,
            "source_type": self.source_type,
            **(self.registry_evidence or {}),
        }
