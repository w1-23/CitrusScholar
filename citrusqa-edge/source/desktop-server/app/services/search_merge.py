"""Stable identity and field merging for web hits and scholarly records."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from itertools import zip_longest
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

_DOI = re.compile(r"10\.\d{4,9}/[^\s<>]+", re.I)
_TRACKING = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid"}
_RICH_FIELDS = {"snippet", "summary", "content", "abstract"}
_PUBMED = re.compile(r"(?:https?://pubmed\.ncbi\.nlm\.nih\.gov/|https?://europepmc\.org/article/med/)(\d+)(?:[/?#]|$)", re.I)
_PMC = re.compile(r"https?://(?:europepmc\.org/articles?/|pmc\.ncbi\.nlm\.nih\.gov/articles/)(pmc\d+)(?:[/?#]|$)", re.I)
_OPENALEX = re.compile(r"https?://(?:api\.)?openalex\.org/(?:works/)?(w\d+)(?:[/?#]|$)", re.I)


def normalized_doi(value: object) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip().casefold().removeprefix("doi:").strip()
    if value.startswith(("http://", "https://")):
        try:
            parts = urlsplit(value)
        except ValueError:
            return ""
        value = parts.path.lstrip("/") if parts.hostname in {"doi.org", "dx.doi.org", "www.doi.org"} else ""
    value = unquote(value).casefold()
    return value if _DOI.fullmatch(value) else ""


def _url_key(url: str) -> str:
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return ""
    if not host or parts.scheme not in {"https", "http"}:
        return ""
    # Preserve meaningful paths and query parameters, including repeated-value order.
    params = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
              if not key.casefold().startswith("utm_") and key.casefold() not in _TRACKING]
    params.sort(key=lambda item: item[0])
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != {"http": 80, "https": 443}[parts.scheme]:
        host = f"{host}:{port}"
    return f"{host}{parts.path or '/'}?{urlencode(params)}"


def _normalized_text(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def _paper_identity(item: dict) -> tuple[set[str], tuple | None]:
    url = item.get("url") or ""
    keys = set()
    for kind, pattern in (("pmid", _PUBMED), ("pmcid", _PMC), ("openalex", _OPENALEX)):
        if match := pattern.match(url):
            keys.add(f"{kind}:{match[1].casefold()}")
    for kind, value in (item.get("identifiers") or {}).items():
        if isinstance(value, str) and value:
            keys.add(f"{kind}:{value.casefold()}")
    title = _normalized_text(item.get("title") or "")
    authors = item.get("authors") or []
    author = _normalized_text(authors[0]) if authors and isinstance(authors[0], str) else ""
    year = item.get("year")
    metadata = (title, year, author) if len(title) >= 20 and type(year) is int and author else None
    return keys, metadata


def _combine(target: dict, item: dict) -> None:
    for key, value in item.items():
        if key in {"sources", "urls"}:
            target[key] = list(dict.fromkeys((*target.get(key, []), *value)))
        elif key == "identifiers":
            target[key] = {**value, **target.get(key, {})}
        elif key in _RICH_FIELDS and isinstance(value, str):
            if len(value.strip()) > len((target.get(key) or "").strip()):
                target[key] = value
        elif key == "authors" and len(value) > len(target.get(key) or []):
            target[key] = value
        elif target.get(key) in (None, "", []):
            target[key] = value


@dataclass(slots=True)
class _Merged:
    item: dict
    keys: set[str]
    metadata: set[tuple]
    ranks: dict[str, int]

    def add(self, candidate: _Merged) -> None:
        _combine(self.item, candidate.item)
        self.keys.update(candidate.keys)
        self.metadata.update(candidate.metadata)
        for provider, rank in candidate.ranks.items():
            self.ranks[provider] = min(rank, self.ranks.get(provider, rank))

    def relevance(self) -> float:
        return sum(1 / (60 + rank) for rank in self.ranks.values())


def _conflicting_ids(first: set[str], second: set[str]) -> bool:
    for namespace in ("pmid:", "pmcid:", "openalex:"):
        left = {key for key in first if key.startswith(namespace)}
        right = {key for key in second if key.startswith(namespace)}
        if left and right and left.isdisjoint(right):
            return True
    return False


def merge(groups: dict[str, list[dict]], *, academic: bool = False) -> list[dict]:
    records: list[_Merged] = []
    # Interleaving gives a stable first encounter to break equal fused scores.
    ranked = [[(provider, item) for item in items] for provider, items in groups.items()]
    for rank, row in enumerate(zip_longest(*ranked), 1):
        for hit in row:
            if hit is None:
                continue
            provider, raw = hit
            item = dict(raw)
            url = item.get("url") or ""
            doi = normalized_doi(item.get("doi")) or normalized_doi(url)
            if doi or academic:
                item["doi"] = doi
            else:
                item.pop("doi", None)
            item.update(sources=[provider], urls=[url] if url else [])
            keys, metadata = _paper_identity(item) if academic else (set(), None)
            if url_key := _url_key(url):
                keys.add(f"url:{url_key}")
            if doi:
                keys.add(f"doi:{doi}")
            candidate = _Merged(item, keys, {metadata} if metadata else set(), {provider: rank})
            matches: list[int] = []
            accepted = keys.copy()
            for index, previous in enumerate(records):
                previous_doi = previous.item.get("doi")
                if doi and previous_doi and doi != previous_doi:
                    continue
                weaker = (candidate.metadata & previous.metadata and provider not in previous.ranks
                          and not _conflicting_ids(accepted, previous.keys))
                if keys & previous.keys or weaker:
                    matches.append(index)
                    accepted.update(previous.keys)
                    doi = doi or previous_doi
            if not matches:
                records.append(candidate)
                continue
            target = records[matches[0]]
            for index in matches[1:]:
                target.add(records[index])
            target.add(candidate)
            for index in reversed(matches[1:]):
                del records[index]
    records.sort(key=_Merged.relevance, reverse=True)
    return [record.item for record in records]
