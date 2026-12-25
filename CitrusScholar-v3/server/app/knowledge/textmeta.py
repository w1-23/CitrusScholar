"""Lightweight metadata reading for citation cards (not a retrieval engine)."""

from __future__ import annotations

import re

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b")
_YEAR = re.compile(r"\b(19|20)\d{2}\b")


def title_of(text: str, fallback: str) -> str:
    for line in text.splitlines()[:40]:
        match = _HEADING.match(line.strip())
        if match and len(match.group(1)) == 1:
            return match.group(2).strip()[:300]
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:300]
    return fallback


def extract_metadata(text: str) -> dict:
    head = "\n".join(text.splitlines()[:80])
    doi = _DOI.search(head) or _DOI.search(text[:4000])
    year = None
    for match in _YEAR.finditer(head):
        value = int(match.group(0))
        if 1950 <= value <= 2035:
            year = value
            break
    return {"doi": doi.group(0).rstrip(".,);") if doi else "", "year": year}
