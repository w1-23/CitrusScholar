"""Academic metadata search: OpenAlex, Crossref, Europe PMC, PubMed E-utilities.

All four return one normalized record shape so the agent sees a single tool.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, asdict, field

import httpx

from ..errors import ApiError

_UA = {"User-Agent": "CitrusScholar-V3/3.0 (research desk; contact: local-admin)", "Accept-Encoding": "identity"}
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_TAGS = re.compile(r"<[^>]+>")
PROVIDERS = ("openalex", "crossref", "europepmc", "pubmed")


@dataclass(frozen=True, slots=True)
class Paper:
    source: str
    title: str
    authors: list[str]
    year: int | None
    doi: str
    venue: str
    abstract: str
    url: str
    cited_by: int | None = None
    open_access: bool | None = None
    identifiers: dict[str, str] = field(default_factory=dict)

    def public(self) -> dict:
        record = asdict(self)
        if not self.identifiers:
            record.pop("identifiers")
        for name, limit in (("title", 500), ("doi", 500), ("venue", 500), ("abstract", 8000), ("url", 2000)):
            record[name] = _bounded_text(record[name], limit)
        record["authors"] = [_bounded_text(author, 250) for author in self.authors]
        return record


async def openalex(query: str, limit: int, *, mailto: str = "") -> list[Paper]:
    params = {"search": query, "per-page": str(limit)}
    if mailto:
        params["mailto"] = mailto
    data = await _get_json("https://api.openalex.org/works", params)
    out = []
    for item in data.get("results", []):
        out.append(
            Paper(
                source="openalex",
                title=_clean(item.get("title") or item.get("display_name") or ""),
                authors=[(a.get("author") or {}).get("display_name", "") for a in item.get("authorships", [])][:12],
                year=item.get("publication_year"),
                doi=(item.get("doi") or "").replace("https://doi.org/", ""),
                venue=((item.get("primary_location") or {}).get("source") or {}).get("display_name", ""),
                abstract=_abstract_from_index(item.get("abstract_inverted_index")),
                url=item.get("doi") or item.get("id") or "",
                cited_by=item.get("cited_by_count"),
                open_access=(item.get("open_access") or {}).get("is_oa"),
                identifiers=_identifiers({**(item.get("ids") or {}), "openalex": item.get("id")}),
            )
        )
    return out


async def crossref(query: str, limit: int) -> list[Paper]:
    data = await _get_json("https://api.crossref.org/works", {"query": query, "rows": str(limit)})
    out = []
    for item in (data.get("message") or {}).get("items", []):
        year = None
        for key in ("published-print", "published-online", "issued"):
            parts = ((item.get(key) or {}).get("date-parts") or [[None]])[0]
            if parts and parts[0]:
                year = int(parts[0])
                break
        out.append(
            Paper(
                source="crossref",
                title=_clean((item.get("title") or [""])[0]),
                authors=[f"{a.get('given', '')} {a.get('family', '')}".strip() for a in item.get("author", [])][:12],
                year=year,
                doi=item.get("DOI", ""),
                venue=(item.get("container-title") or [""])[0],
                abstract=_clean(_TAGS.sub(" ", item.get("abstract", ""))),
                url=f"https://doi.org/{item.get('DOI', '')}" if item.get("DOI") else "",
            )
        )
    return out


async def europepmc(query: str, limit: int) -> list[Paper]:
    data = await _get_json(
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        {"query": query, "format": "json", "pageSize": str(limit), "resultType": "core"},
    )
    out = []
    for item in (data.get("resultList") or {}).get("result", []):
        out.append(
            Paper(
                source="europepmc",
                title=_clean(item.get("title", "")),
                authors=[a for a in (item.get("authorString", "") or "").split(",") if a.strip()][:12],
                year=int(item["pubYear"]) if str(item.get("pubYear", "")).isdigit() else None,
                doi=item.get("doi", ""),
                venue=item.get("journalTitle", ""),
                abstract=_clean(item.get("abstractText", "")),
                url=f"https://europepmc.org/article/{item.get('source', 'MED')}/{item.get('id', '')}",
                open_access={"Y": True, "N": False}.get(item.get("isOpenAccess")),
                identifiers=_identifiers(item),
            )
        )
    return out


async def pubmed(query: str, limit: int) -> list[Paper]:
    search = await _get_json(
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
        {"db": "pubmed", "term": query, "retmode": "json", "retmax": str(limit)},
    )
    ids = ((search.get("esearchresult") or {}).get("idlist") or [])[:limit]
    if not ids:
        return []
    summary = await _get_json(
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
        {"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
    )
    result = summary.get("result") or {}
    out = []
    for pmid in ids:
        item = result.get(pmid) or {}
        if not item:
            continue
        article_ids = {row.get("idtype"): row.get("value") for row in item.get("articleids", [])}
        doi = article_ids.get("doi") or ""
        out.append(
            Paper(
                source="pubmed",
                title=_clean(item.get("title", "")),
                authors=[a.get("name", "") for a in item.get("authors", [])][:12],
                year=int(item["pubdate"][:4]) if str(item.get("pubdate", ""))[:4].isdigit() else None,
                doi=doi,
                venue=item.get("fulljournalname", "") or item.get("source", ""),
                abstract="",
                url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                identifiers=_identifiers({**article_ids, "pmid": pmid}),
            )
        )
    return out


def _identifiers(fields: dict) -> dict[str, str]:
    values = {"pmid": fields.get("pmid"), "pmcid": fields.get("pmcid") or fields.get("pmc"), "openalex": fields.get("openalex")}
    patterns = {"pmid": r"[1-9][0-9]*", "pmcid": r"pmc[0-9]+", "openalex": r"w[0-9]+"}
    result = {}
    for name, value in values.items():
        if isinstance(value, (str, int)):
            value = str(value).strip().rstrip("/").rsplit("/", 1)[-1].casefold()
            if len(value) <= 24 and re.fullmatch(patterns[name], value):
                result[name] = value
    return result


def parse_providers(value: str | list[str]) -> tuple[str, ...]:
    values = value.split(",") if isinstance(value, str) else value
    names = tuple(dict.fromkeys(name.strip() for name in values if name.strip()))
    if not names or any(name not in PROVIDERS for name in names):
        raise ApiError("bad_provider", "未知学术源", 400)
    return names


async def search_provider(provider: str, query: str, limit: int) -> list[Paper]:
    handlers = {"openalex": openalex, "crossref": crossref, "europepmc": europepmc, "pubmed": pubmed}
    return (await handlers[provider](query, limit))[:limit]


async def by_doi(doi: str) -> Paper | None:
    """Exact DOI metadata from Crossref's works endpoint."""
    doi = (doi or "").strip()
    if not doi:
        return None
    async with httpx.AsyncClient(timeout=25, headers=_UA, follow_redirects=True) as client:
        response = await client.get(f"https://api.crossref.org/works/{doi}")
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise ApiError("upstream_error", "DOI 查询失败", 502, detail={"status": response.status_code})
    message = (response.json() or {}).get("message") or {}
    year = None
    for key in ("published-print", "published-online", "issued"):
        parts = ((message.get(key) or {}).get("date-parts") or [[None]])[0]
        if parts and parts[0]:
            year = int(parts[0])
            break
    return Paper(
        source="crossref",
        title=_clean((message.get("title") or [""])[0]),
        authors=[f"{a.get('given', '')} {a.get('family', '')}".strip() for a in message.get("author", [])][:20],
        year=year,
        doi=message.get("DOI", doi),
        venue=(message.get("container-title") or [""])[0],
        abstract=_clean(_TAGS.sub(" ", message.get("abstract", ""))),
        url=f"https://doi.org/{message.get('DOI', doi)}",
    )


async def _get_json(url: str, params: dict) -> dict:
    async with httpx.AsyncClient(timeout=25, headers=_UA, follow_redirects=True) as client:
        async with client.stream("GET", url, params=params) as response:
            if response.status_code == 404:
                return {}
            if response.status_code >= 400:
                raise ApiError("upstream_error", "学术接口返回错误", 502, detail={"status": response.status_code, "host": url})
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("Unsupported academic response encoding")
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise ValueError("Academic response exceeds byte limit")
                data.extend(chunk)
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("Invalid academic response shape")
    return payload


def _bounded_text(value: object, limit: int) -> str:
    return value[:limit].encode("utf-8", errors="replace").decode("utf-8") if isinstance(value, str) else ""


def _abstract_from_index(index) -> str:
    if not isinstance(index, dict):
        return ""
    positions: list[tuple[int, str]] = []
    for word, places in index.items():
        for place in places:
            positions.append((int(place), word))
    positions.sort()
    return " ".join(word for _, word in positions)[:4000]


def _clean(value: str) -> str:
    return html.unescape(_TAGS.sub("", value or "")).strip()
