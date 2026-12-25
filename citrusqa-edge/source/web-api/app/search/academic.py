"""External scholarly databases (no web search, no DeepSeek).

The web product may enrich an answer with public bibliographic data. These are
documented, key-less scholarly APIs; every call is read-only, rate-limited by a
small in-process cache, and never returns arbitrary page content.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

import httpx

from ..config import Settings

_PUBMED = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_TAG = re.compile(r"<[^>]+>")


@dataclass(slots=True)
class Paper:
    source: str
    title: str
    authors: str = ""
    year: int | None = None
    doi: str = ""
    url: str = ""
    abstract: str = ""

    def public(self) -> dict:
        return {
            "source": self.source,
            "title": self.title[:400],
            "authors": self.authors[:200],
            "year": self.year,
            "doi": self.doi,
            "url": self.url,
            "abstract": self.abstract[:900],
        }


@dataclass(slots=True)
class _CacheEntry:
    at: float
    rows: list[Paper] = field(default_factory=list)


class AcademicSearch:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._cache: dict[str, _CacheEntry] = {}
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self.settings.academic_enabled

    async def search(self, query: str, *, limit: int = 6) -> list[Paper]:
        text = (query or "").strip()[:300]
        if not text:
            return []
        key = f"{text.lower()}|{limit}"
        now = time.monotonic()
        entry = self._cache.get(key)
        if entry and now - entry.at < self.settings.academic_cache_seconds:
            return entry.rows
        async with self._lock:
            entry = self._cache.get(key)
            if entry and time.monotonic() - entry.at < self.settings.academic_cache_seconds:
                return entry.rows
            rows = await self._fetch(text, limit)
            if len(self._cache) > 500:
                oldest = sorted(self._cache.items(), key=lambda item: item[1].at)[:200]
                for name, _ in oldest:
                    self._cache.pop(name, None)
            self._cache[key] = _CacheEntry(at=time.monotonic(), rows=rows)
            return rows

    async def _fetch(self, query: str, limit: int) -> list[Paper]:
        per_source = max(2, min(limit, 8))
        timeout = self.settings.academic_timeout
        async with httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": self.settings.user_agent, "Accept": "application/json"},
            follow_redirects=True,
        ) as client:
            results = await asyncio.gather(
                self._openalex(client, query, per_source),
                self._europepmc(client, query, per_source),
                self._crossref(client, query, per_source),
                self._pubmed(client, query, per_source),
                return_exceptions=True,
            )
        rows: list[Paper] = []
        seen: set[str] = set()
        for batch in results:
            if isinstance(batch, Exception):
                continue
            for paper in batch:
                fingerprint = (paper.doi or paper.title).lower()
                if not fingerprint or fingerprint in seen:
                    continue
                seen.add(fingerprint)
                rows.append(paper)
                if len(rows) >= limit:
                    return rows
        return rows

    # ---------------------------------------------------------------- sources
    async def _openalex(self, client: httpx.AsyncClient, query: str, limit: int) -> list[Paper]:
        response = await client.get(
            "https://api.openalex.org/works",
            params={"search": query, "per-page": limit, "mailto": "web@pischolar.local"},
        )
        response.raise_for_status()
        rows: list[Paper] = []
        for item in (response.json().get("results") or [])[:limit]:
            doi = str(item.get("doi") or "").replace("https://doi.org/", "")
            authors = ", ".join(
                (author.get("author") or {}).get("display_name", "")
                for author in (item.get("authorships") or [])[:4]
                if (author.get("author") or {}).get("display_name")
            )
            rows.append(
                Paper(
                    source="OpenAlex",
                    title=str(item.get("title") or item.get("display_name") or ""),
                    authors=authors,
                    year=item.get("publication_year"),
                    doi=doi,
                    url=f"https://doi.org/{doi}" if doi else str(item.get("id") or ""),
                    abstract=_abstract_from_index(item.get("abstract_inverted_index")),
                )
            )
        return [row for row in rows if row.title]

    async def _crossref(self, client: httpx.AsyncClient, query: str, limit: int) -> list[Paper]:
        response = await client.get(
            "https://api.crossref.org/works",
            params={"query.bibliographic": query, "rows": limit, "select": "DOI,title,author,issued,abstract"},
        )
        response.raise_for_status()
        rows: list[Paper] = []
        for item in ((response.json().get("message") or {}).get("items") or [])[:limit]:
            doi = str(item.get("DOI") or "")
            issued = (item.get("issued") or {}).get("date-parts") or [[None]]
            authors = ", ".join(
                " ".join(part for part in (author.get("given"), author.get("family")) if part)
                for author in (item.get("author") or [])[:4]
            )
            rows.append(
                Paper(
                    source="Crossref",
                    title=" ".join(item.get("title") or [])[:400],
                    authors=authors,
                    year=issued[0][0] if issued and issued[0] else None,
                    doi=doi,
                    url=f"https://doi.org/{doi}" if doi else "",
                    abstract=_TAG.sub(" ", str(item.get("abstract") or "")).strip(),
                )
            )
        return [row for row in rows if row.title]

    async def _europepmc(self, client: httpx.AsyncClient, query: str, limit: int) -> list[Paper]:
        response = await client.get(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            params={"query": query, "format": "json", "pageSize": limit, "resultType": "core"},
        )
        response.raise_for_status()
        rows: list[Paper] = []
        for item in ((response.json().get("resultList") or {}).get("result") or [])[:limit]:
            doi = str(item.get("doi") or "")
            rows.append(
                Paper(
                    source="Europe PMC",
                    title=str(item.get("title") or ""),
                    authors=str(item.get("authorString") or "")[:200],
                    year=int(item["pubYear"]) if str(item.get("pubYear") or "").isdigit() else None,
                    doi=doi,
                    url=f"https://doi.org/{doi}" if doi else f"https://europepmc.org/article/{item.get('source', 'MED')}/{item.get('id', '')}",
                    abstract=str(item.get("abstractText") or ""),
                )
            )
        return [row for row in rows if row.title]

    async def _pubmed(self, client: httpx.AsyncClient, query: str, limit: int) -> list[Paper]:
        search = await client.get(
            f"{_PUBMED}/esearch.fcgi",
            params={"db": "pubmed", "term": query, "retmode": "json", "retmax": limit, "sort": "relevance"},
        )
        search.raise_for_status()
        ids = ((search.json().get("esearchresult") or {}).get("idlist")) or []
        if not ids:
            return []
        summary = await client.get(
            f"{_PUBMED}/esummary.fcgi",
            params={"db": "pubmed", "id": ",".join(ids[:limit]), "retmode": "json"},
        )
        summary.raise_for_status()
        result = summary.json().get("result") or {}
        rows: list[Paper] = []
        for pmid in ids[:limit]:
            item = result.get(pmid) or {}
            if not item.get("title"):
                continue
            doi = ""
            for identifier in item.get("articleids") or []:
                if identifier.get("idtype") == "doi":
                    doi = str(identifier.get("value") or "")
                    break
            rows.append(
                Paper(
                    source="PubMed",
                    title=str(item.get("title") or ""),
                    authors=str(item.get("authors") or ""),
                    year=int(str(item.get("pubdate") or "")[:4]) if str(item.get("pubdate") or "")[:4].isdigit() else None,
                    doi=doi,
                    url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                )
            )
        return rows


def _abstract_from_index(index: object) -> str:
    """OpenAlex stores abstracts as an inverted index; rebuild readable text."""
    if not isinstance(index, dict):
        return ""
    positions: list[tuple[int, str]] = []
    for word, spots in index.items():
        if isinstance(spots, list):
            positions.extend((int(spot), word) for spot in spots if isinstance(spot, int))
    positions.sort()
    return " ".join(word for _, word in positions)[:1200]


__all__ = ["AcademicSearch", "Paper"]
