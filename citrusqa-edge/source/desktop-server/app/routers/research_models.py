"""Input schemas shared by public and protected search and browse routes."""
from __future__ import annotations

from pydantic import BaseModel, Field

from ..services.browse_documents import INITIAL_CHARS, MAX_CHARS


class SearchBody(BaseModel):
    query: str | None = Field(default=None, min_length=1, max_length=500)
    limit: int | None = Field(default=None, ge=1, le=20)
    per_engine: int | None = Field(default=None, ge=1, le=20)
    page_size: int | None = Field(default=None, ge=1, le=20)
    language: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}(?:-[A-Za-z]{2,4})?$", max_length=7)
    days: int | None = Field(default=None, strict=True, ge=1, le=365)
    cursor: str | None = Field(default=None, min_length=1, max_length=100)


class AcademicSearchBody(BaseModel):
    query: str | None = Field(default=None, min_length=1, max_length=500)
    limit: int | None = Field(default=None, ge=1, le=25)
    per_source: int | None = Field(default=None, ge=1, le=25)
    page_size: int | None = Field(default=None, ge=1, le=25)
    providers: str | list[str] | None = None
    cursor: str | None = Field(default=None, min_length=1, max_length=100)


class FetchBody(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    max_chars: int = Field(default=INITIAL_CHARS, ge=1000, le=MAX_CHARS)
    offset: int = Field(default=0, ge=0, lt=MAX_CHARS, strict=True)
    browse_cursor: str | None = Field(default=None, min_length=1, max_length=100)


class LegacyFetchBody(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    max_chars: int = Field(default=20000, ge=1000, le=MAX_CHARS)
