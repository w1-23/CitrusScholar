"""Resolve a cited publication to one certified local PDF without altering its citation."""
from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

_DOI = re.compile(r"10\.\d{4,9}/[-._;()/:+A-Z0-9]+", re.I | re.ASCII)
_PII = re.compile(r"S[0-9X]{16}", re.I | re.ASCII)


def _normalize_doi(value: str) -> str:
    value = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", value.strip(), flags=re.I)
    return value.lower() if _DOI.fullmatch(value) else ""


def _page_id(url: str) -> tuple[str, str] | None:
    if not url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"https", "http"} or parts.username is not None or parts.port is not None:
            return None
        host, path = parts.hostname, unquote(parts.path)
    except ValueError:
        return None
    if host in {"doi.org", "dx.doi.org"}:
        doi = _normalize_doi(path.removeprefix("/"))
        return ("doi", doi) if doi else None
    if host in {"www.sciencedirect.com", "sciencedirect.com"}:
        match = re.fullmatch(r"/science/article/(?:abs/)?pii/(S[0-9X]{16})/?", path, re.I | re.ASCII)
        return ("pii", match[1].upper()) if match else None
    if host in {"www.cell.com", "cell.com"}:
        match = re.fullmatch(r"/[a-z0-9-]+/(?:abstract|fulltext|pdf)/(S\d{4}-\d{3}[\dX]\(\d{2}\)\d{5}-[\dX])(?:\.pdf)?/?", path, re.I | re.ASCII)
        if match:
            pii = re.sub(r"[-()]", "", match[1]).upper()
            return ("pii", pii) if _PII.fullmatch(pii) else None
    if host == "pubmed.ncbi.nlm.nih.gov":
        match = re.fullmatch(r"/([1-9]\d{0,9})/?", path, re.ASCII)
        return ("pmid", match[1]) if match else None
    if host in {"europepmc.org", "www.europepmc.org", "dev.europepmc.org"}:
        match = re.fullmatch(r"/article/MED/([1-9]\d{0,9})/?", path, re.I | re.ASCII)
        return ("pmid", match[1]) if match else None
    return None


def _asset_path(root: Path, relative_path: str, suffix: str) -> Path | None:
    if not isinstance(relative_path, str) or not relative_path or "\\" in relative_path:
        return None
    if any(part in {"", ".", ".."} for part in relative_path.split("/")):
        return None
    candidate = root / relative_path
    try:
        if candidate.suffix.lower() == suffix and candidate.resolve(strict=True) == candidate and candidate.is_file():
            return candidate
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _certified_pdf(root: Path, relative_path: str, digest: str, *, verify_digest: bool = False) -> bool:
    if not re.fullmatch(r"[a-f0-9]{64}", digest or ""):
        return False
    candidate = _asset_path(root, relative_path, ".pdf")
    if candidate is None:
        return False
    try:
        with candidate.open("rb") as stream:
            if stream.read(5) != b"%PDF-":
                return False
            if not verify_digest:
                return True
            stream.seek(0)
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except OSError:
        return False


def _exact_fields(kind: str, doi: str, url: str) -> dict[str, str] | None:
    page = _page_id(url)
    exact_doi = _normalize_doi(doi)
    if kind not in {"web", "paper"} or (url and not page) or (not page and not exact_doi):
        return None
    if doi and not exact_doi:
        return None
    fields = dict([page] if page else [])
    if exact_doi:
        if "doi" in fields and fields["doi"] != exact_doi:
            return None
        fields["doi"] = exact_doi
    if kind == "web" and not page:
        return None

    return fields


_METADATA = "CASE WHEN json_valid(v.metadata_json) THEN v.metadata_json ELSE '{}' END"
_KEYS = {"doi": "lower(trim(v.doi))", "pii": f"upper(json_extract({_METADATA}, '$.external_ids.pii'))",
         "pmid": f"CAST(json_extract({_METADATA}, '$.external_ids.pmid') AS TEXT)"}
_ACTIVE = """
    FROM versions v JOIN documents d USING (version_id)
    JOIN datasets ds ON ds.dataset_id = d.dataset_id AND ds.library = v.library
    WHERE ds.library IN ('core','supplement') AND d.status = 'indexed'
      AND d.document_id IS NOT NULL
"""
_SOURCE_ID = re.compile(r"doc_a_[0-9a-f]{32}")


def _where(fields: dict[str, str]) -> str:
    return " AND ".join(f"{_KEYS[key]} = ?" for key in fields)


def resolve_citation_pdf(registry: Path, *, kind: str, doi: str = "", url: str = "") -> dict | None:
    fields = _exact_fields(kind, doi, url)
    if fields is None:
        return None
    try:
        registry = registry.resolve(strict=True)
        with closing(sqlite3.connect(registry.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            rows = db.execute(f"""
                SELECT DISTINCT v.source_id, v.title, v.doi, v.original_pdf_path, v.pdf_sha256 {_ACTIVE}
                  AND v.pdf_exists = 1 AND v.pdf_match_status = 'matched' AND {_where(fields)}
                LIMIT 2
            """, tuple(fields.values())).fetchall()
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return None
    if len(rows) != 1:
        return None
    source_id, title, found_doi, asset, digest = rows[0]
    if not _SOURCE_ID.fullmatch(source_id) or not _certified_pdf(registry.parent, asset, digest):
        return None
    return {"source_id": source_id, "title": title, "doi": found_doi or ""}


_YAML = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.M | re.S)


def _reachable_markdown(root: Path, asset: str, digest: str, body_digest: str) -> bool:
    candidate = _asset_path(root, asset, ".md")
    if candidate is None:
        return False
    try:
        data = candidate.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            return False
        text = data.decode("utf-8-sig")
        match = _YAML.match(text)
        body = text[match.end():].lstrip("\r\n") if match else text
        return bool(body.strip()) and hashlib.sha256(body.encode("utf-8")).hexdigest() == body_digest
    except (OSError, UnicodeError):
        return False


def _resolve_library_source(db, root: Path, fields: dict[str, str]) -> dict | None:
    rows = db.execute(f"""
        SELECT DISTINCT v.source_id, v.title, v.doi, v.work_id, v.original_pdf_path,
            v.pdf_sha256, v.pdf_exists, v.pdf_match_status, v.normalized_md_path,
            v.normalized_md_sha256, v.body_sha256 {_ACTIVE}
        AND {_where(fields)} ORDER BY v.source_id LIMIT 33
    """, tuple(fields.values())).fetchall()
    if not rows or len(rows) > 32 or len({row[3] for row in rows}) != 1:
        return None
    if len({_normalize_doi(row[2]) for row in rows if row[2]}) > 1:
        return None
    markdown = None
    for source_id, title, doi, _, pdf, pdf_hash, exists, state, md, md_hash, body_hash in rows:
        if not isinstance(source_id, str) or not _SOURCE_ID.fullmatch(source_id):
            continue
        source = {"source_id": source_id, "title": title, "doi": doi or fields.get("doi", "")}
        if exists and state == "matched" and _certified_pdf(root, pdf, pdf_hash, verify_digest=True):
            return {**source, "pdf_available": True}
        if markdown is None and _reachable_markdown(root, md, md_hash, body_hash):
            markdown = {**source, "pdf_available": False}
    return markdown


def resolve_library_citations(registry: Path, citations: list[dict]) -> list[dict | None]:
    """Resolve exact identity hints within the shared, indexed account corpus."""
    result: list[dict | None] = [None] * len(citations)
    cache: dict[tuple[tuple[str, str], ...], dict | None] = {}
    try:
        registry = registry.resolve(strict=True)
        with closing(sqlite3.connect(registry.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("BEGIN")
            for index, citation in enumerate(citations):
                fields = _exact_fields(citation["kind"], citation.get("doi") or "", citation.get("url") or "")
                if fields is None:
                    continue
                key = tuple(sorted(fields.items()))
                if key not in cache:
                    cache[key] = _resolve_library_source(db, registry.parent, fields)
                result[index] = cache[key]
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return [None] * len(citations)
    return result
