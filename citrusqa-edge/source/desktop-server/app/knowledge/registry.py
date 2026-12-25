"""Read-only Task A version, asset and citation registry."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from ..errors import ApiError

CORPUS_VERSION = "paper-task-a"
EXACT_FIELDS = frozenset({"species", "disease", "research_method", "title", "doi"})
_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", re.I)
_EXACT_JSON_MATCH = """EXISTS (
    SELECT 1 FROM json_each(CASE WHEN json_valid(v.metadata_json) THEN v.metadata_json ELSE '{}' END, ?)
    WHERE type='text' AND value=?
)"""
_SOURCE = re.compile(r"doc_a_[0-9a-f]{32}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SHA = re.compile(r"[0-9a-f]{64}")
_YAML = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.M | re.S)
_ACTIVE = """
    FROM versions v JOIN documents d ON d.version_id=v.version_id
    JOIN datasets s ON s.dataset_id=d.dataset_id AND s.library=v.library
"""
_CHUNKS = """
    JOIN chunks c ON c.dataset_id=d.dataset_id AND c.document_id=d.document_id
                 AND c.version_id=v.version_id
"""
_CHUNK_FIELDS = """
    c.chunk_id,c.content,c.content_sha256,c.section_path,c.start_offset,
    c.end_offset,c.page_start,c.page_end,c.anchor_status
"""


def _unavailable() -> ApiError:
    return ApiError("registry_unavailable", "文献注册表暂不可用", 503)


def _unknown() -> ApiError:
    return ApiError("source_unknown", "未找到该文献或片段", 404)


def _invalid_asset() -> ApiError:
    return ApiError("source_unreadable", "登记的文献文件不可用", 503)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(value, expected):
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        return expected()
    return result if isinstance(result, expected) else expected()


def _strings(value) -> list[str]:
    return [item for item in value if isinstance(item, str) and item] if isinstance(value, list) else []


class PaperRegistry:
    def __init__(self, path: Path, dataset_ids: tuple[str, ...], *, root: Path | None = None):
        self.path = path.resolve()
        self.root = root.resolve() if root is not None else self.path.parent
        self.dataset_ids = tuple(dict.fromkeys(dataset_ids))

    @contextmanager
    def _open(self):
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                yield db
        except sqlite3.Error as exc:
            raise _unavailable() from exc

    def _datasets(self, db) -> dict[str, str]:
        if len(self.dataset_ids) != 2 or not all(_ID.fullmatch(value) for value in self.dataset_ids):
            raise _unavailable()
        rows = db.execute("SELECT library,dataset_id FROM datasets WHERE dataset_id IN (?,?)", self.dataset_ids)
        datasets = {row["library"]: row["dataset_id"] for row in rows}
        if set(datasets) != {"core", "supplement"}:
            raise _unavailable()
        return datasets

    def selected_datasets(self, library: str | None = None) -> tuple[str, ...]:
        if library not in (None, "core", "supplement"):
            raise ApiError("invalid_library", "文献库范围无效", 400)
        with self._open() as db:
            datasets = self._datasets(db)
        return (datasets[library],) if library else (datasets["core"], datasets["supplement"])

    def scoped_documents(self, dataset_ids: tuple[str, ...], filters: dict) -> set[tuple[str, str]] | None:
        """Return indexed dataset/document pairs matching every supplied exact filter."""
        keys = sorted(EXACT_FIELDS.intersection(filters))
        if not keys:
            return None
        conditions = []
        values = []
        for key in keys:
            value = filters[key]
            if not isinstance(value, str) or not value.strip() or len(value) > 2000:
                raise ApiError("invalid_exact_filter", "文献筛选条件必须是非空字符串", 400)
            value = value.strip()
            if key == "doi":
                conditions.append("v.doi=?")
                values.append(_DOI_PREFIX.sub("", value).casefold())
            elif key == "title":
                conditions.append("v.title=?")
                values.append(value)
            else:
                conditions.append(_EXACT_JSON_MATCH)
                values.extend((f"$.{key}", value))
        slots = ",".join("?" for _ in dataset_ids)
        sql = ("SELECT d.dataset_id,d.document_id " + _ACTIVE
               + f"WHERE d.dataset_id IN ({slots}) AND d.status='indexed' AND "
               + " AND ".join(conditions))
        with self._open() as db:
            return {(row["dataset_id"], row["document_id"])
                    for row in db.execute(sql, (*dataset_ids, *values))
                    if isinstance(row["document_id"], str) and _ID.fullmatch(row["document_id"])}

    def _find_source(self, db, source_id: str):
        if not _SOURCE.fullmatch(source_id):
            raise _unknown()
        datasets = self._datasets(db)
        row = db.execute("SELECT v.*,d.dataset_id,d.document_id " + _ACTIVE + """
            WHERE v.source_id=? AND d.dataset_id IN (?,?) AND d.status='indexed'
                AND d.document_id IS NOT NULL
        """, (source_id, datasets["core"], datasets["supplement"])).fetchone()
        if row is None:
            raise _unknown()
        return row

    def search_records(self, dataset_ids: tuple[str, ...], hits) -> list:
        records = []
        with self._open() as db:
            for hit in hits:
                if hit.dataset_id not in dataset_ids or not all(_ID.fullmatch(value) for value in (hit.document_id, hit.id)):
                    continue
                key = (hit.dataset_id, hit.document_id, hit.id)
                row = db.execute("SELECT v.*, " + _CHUNK_FIELDS + _ACTIVE + _CHUNKS + """
                    WHERE d.dataset_id=? AND d.document_id=? AND c.chunk_id=? AND d.status='indexed'
                """, key).fetchone()
                if row is None or not _SOURCE.fullmatch(row["source_id"]) or not self._valid_content(row):
                    continue
                try:
                    reported_digest = _sha(hit.content.encode("utf-8"))
                except UnicodeError:
                    continue
                if reported_digest == row["content_sha256"]:
                    records.append((hit, row))
        return records

    def _asset(self, relative: str, suffix: str):
        """Open a regular file beneath the corpus root without following links."""
        if not isinstance(relative, str) or "\\" in relative or "\x00" in relative:
            raise _invalid_asset()
        parts = relative.split("/")
        if any(part in {"", ".", ".."} for part in parts) or Path(parts[-1]).suffix.lower() != suffix:
            raise _invalid_asset()
        stream = None
        try:
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for part in parts[:-1]:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                    os.close(directory)
                    directory = child
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
                stream = os.fdopen(fd, "rb")
            finally:
                os.close(directory)
            if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return stream
        except (OSError, ValueError) as exc:
            if stream is not None:
                stream.close()
            raise _invalid_asset() from exc
        if stream is not None:
            stream.close()
        raise _invalid_asset()

    def _body(self, row) -> str:
        try:
            with self._asset(row["normalized_md_path"], ".md") as stream:
                data = stream.read()
            if _sha(data) != row["normalized_md_sha256"]:
                raise _invalid_asset()
            text = data.decode("utf-8-sig")
            match = _YAML.match(text)
            body = text[match.end():].lstrip("\r\n") if match else text
            if _sha(body.encode("utf-8")) != row["body_sha256"]:
                raise _invalid_asset()
        except (OSError, UnicodeError) as exc:
            raise _invalid_asset() from exc
        return body

    def _pdf(self, row):
        if row["pdf_match_status"] != "matched" or not _SHA.fullmatch(row["pdf_sha256"] or ""):
            raise ApiError("pdf_unavailable", "没有已核验的 PDF", 404)
        return self._asset(row["original_pdf_path"], ".pdf")

    def _pdf_available(self, row) -> bool:
        try:
            with self._pdf(row) as stream:
                return stream.read(5) == b"%PDF-"
        except (ApiError, OSError):
            return False

    def open_pdf(self, source_id: str):
        with self._open() as db:
            row = self._find_source(db, source_id)
        stream = self._pdf(row)
        try:
            if stream.read(5) != b"%PDF-":
                raise _invalid_asset()
            stream.seek(0)
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            if digest.hexdigest() != row["pdf_sha256"]:
                raise _invalid_asset()
            stream.seek(0)
        except OSError as exc:
            stream.close()
            raise _invalid_asset() from exc
        except BaseException:
            stream.close()
            raise
        return stream

    @staticmethod
    def _valid_content(row) -> bool:
        return _sha(row["content"].encode("utf-8")) == row["content_sha256"]

    def identity(self, row) -> dict:
        return {
            "source_id": row["source_id"], "source_version": row["version_id"],
            "source_type": "core",
            "work_id": row["work_id"], "version_id": row["version_id"], "library": row["library"],
            "offset_unit": "codepoint", "pdf_available": self._pdf_available(row),
        }

    @staticmethod
    def metadata(row) -> dict:
        meta = _json(row["metadata_json"], dict)
        year = meta.get("year")
        if isinstance(year, str) and re.fullmatch(r"[0-9]{4}", year):
            year = int(year)
        return {
            "title": row["title"], "doi": row["doi"] or "", "authors": _strings(meta.get("authors")),
            "year": year if type(year) is int else None,
            "license": meta["license"] if isinstance(meta.get("license"), str) else "",
        }

    @staticmethod
    def _anchor(row, body: str, *, pdf_available: bool) -> dict:
        section = _strings(_json(row["section_path"], list))
        start, end = row["start_offset"], row["end_offset"]
        status = row["anchor_status"]
        located = status == "exact" and type(start) is int and type(end) is int and 0 <= start < end <= len(body)
        page_start, page_end = row["page_start"], row["page_end"]
        valid_pages = pdf_available and type(page_start) is int and type(page_end) is int and 0 < page_start <= page_end
        return {
            "chunk_id": row["chunk_id"], "section": " / ".join(section), "section_path": section,
            "char_start": start if located else 0, "char_end": end if located else 0,
            "located": located, "canonical": located,
            "anchor_status": "exact" if located else "section_only" if status == "section_only" and section else "unlocated",
            "page_start": page_start if valid_pages else None, "page_end": page_end if valid_pages else None,
        }

    @staticmethod
    def _passage(body: str, anchor: dict, raw: str) -> str:
        if anchor["located"]:
            return body[anchor["char_start"]:anchor["char_end"]]
        return raw

    def search_evidence(self, row) -> dict:
        identity = self.identity(row)
        body = self._body(row)
        anchor = self._anchor(row, body, pdf_available=identity["pdf_available"])
        return {**identity, **self.metadata(row), **anchor,
                "text": self._passage(body, anchor, row["content"]), "score_type": "ragflow_similarity"}

    def source(self, source_id: str, chunk_id: str | None = None, *, include_markdown: bool = False) -> dict:
        if chunk_id is not None and not _ID.fullmatch(chunk_id):
            raise _unknown()
        with self._open() as db:
            row = self._find_source(db, source_id)
            params = (row["dataset_id"], row["document_id"], row["version_id"])
            query = "SELECT " + _CHUNK_FIELDS + " FROM chunks c WHERE dataset_id=? AND document_id=? AND version_id=?"
            if chunk_id is None:
                chunks = db.execute(query + " ORDER BY chunk_index,chunk_id", params).fetchall()
            else:
                chunk = db.execute(query + " AND chunk_id=?", (*params, chunk_id)).fetchone()
                if chunk is None or not self._valid_content(chunk):
                    raise _unknown()
        body = self._body(row)
        identity = self.identity(row)
        if chunk_id is None:
            return {**identity, **self.metadata(row), "markdown": body,
                    "chunks": [self._anchor(chunk, body, pdf_available=identity["pdf_available"])
                               for chunk in chunks if self._valid_content(chunk)]}
        anchor = self._anchor(chunk, body, pdf_available=identity["pdf_available"])
        content = self._passage(body, anchor, chunk["content"])
        if anchor["located"]:
            start, end = anchor["char_start"], anchor["char_end"]
            window_start = max(start - 600, 0)
            context = body[window_start:end + 600]
            highlight_start, highlight_end = start - window_start, end - window_start
        else:
            context = content
            highlight_start = highlight_end = 0
        return {**identity, **anchor, "text": content, "context": context,
                "highlight_start": highlight_start, "highlight_end": highlight_end,
                **({"markdown": body} if include_markdown else {})}
