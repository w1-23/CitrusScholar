"""Deterministic map between RAGFlow documents and the authorized Markdown corpus.

RAGFlow stays the only retrieval engine. This table only remembers which local
Markdown file a retrieved document came from, so a citation can be resolved back
to the exact original text and highlighted.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents(
  doc_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL UNIQUE,
  relative_path TEXT NOT NULL UNIQUE,
  sha256 TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  year INTEGER,
  doi TEXT NOT NULL DEFAULT '',
  chunk_count INTEGER NOT NULL DEFAULT 0,
  parsed_at INTEGER,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def source_id_for(relative_path: str) -> str:
    return "doc_" + hashlib.sha256(relative_path.encode("utf-8")).hexdigest()[:24]


class CorpusMap:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._cache: dict[str, dict] = {}

    # ------------------------------------------------------------------ write
    def upsert(self, *, doc_id: str, relative_path: str, sha256: str, title: str = "",
               year: int | None = None, doi: str = "", chunk_count: int = 0, parsed: bool = False) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO documents(doc_id,source_id,relative_path,sha256,title,year,doi,chunk_count,parsed_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,strftime('%s','now'))"
                " ON CONFLICT(doc_id) DO UPDATE SET source_id=excluded.source_id, relative_path=excluded.relative_path,"
                " sha256=excluded.sha256, title=excluded.title, year=excluded.year, doi=excluded.doi,"
                " chunk_count=excluded.chunk_count, parsed_at=excluded.parsed_at, updated_at=excluded.updated_at",
                (doc_id, source_id_for(relative_path), relative_path, sha256, title, year, doi,
                 chunk_count, int(__import__("time").time()) if parsed else None),
            )
        self._cache.pop(doc_id, None)

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def meta(self, key: str, default: str = "") -> str:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    # ------------------------------------------------------------------- read
    def by_doc(self, doc_id: str) -> dict | None:
        cached = self._cache.get(doc_id)
        if cached:
            return cached
        row = self._conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        self._cache[doc_id] = data
        if len(self._cache) > 4096:
            self._cache.clear()
        return data

    def by_source(self, source_id: str) -> dict | None:
        row = self._conn.execute("SELECT * FROM documents WHERE source_id=?", (source_id,)).fetchone()
        return dict(row) if row else None

    def existing(self) -> dict[str, dict]:
        return {r["relative_path"]: dict(r) for r in self._conn.execute("SELECT * FROM documents")}

    def counts(self) -> dict:
        total = self._conn.execute("SELECT COUNT(*) c FROM documents").fetchone()["c"]
        parsed = self._conn.execute("SELECT COUNT(*) c FROM documents WHERE parsed_at IS NOT NULL").fetchone()["c"]
        return {"documents": total, "parsed": parsed}

    def set_chunks(self, doc_id: str, chunk_count: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE documents SET chunk_count=?, parsed_at=strftime('%s','now') WHERE doc_id=?",
                               (chunk_count, doc_id))
        self._cache.pop(doc_id, None)
