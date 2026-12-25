"""Direct-first page extraction and scoped continuation over a bounded snapshot."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from functools import partial
from secrets import token_urlsafe
from time import monotonic

from ..errors import ApiError
from . import publicbrowse
from .inflight import InFlight
from .search_batch import CURSOR_SECONDS
from .searchproviders import SearchProviders, text

INITIAL_CHARS = 8000
MAX_CHARS = 60000
_MAX_DOCUMENTS = 64
_FALLBACK_ERRORS = {"browse_http_error", "browse_no_text", "browse_unavailable", "browse_timeout", "browse_unreadable"}


@dataclass(slots=True)
class Document:
    scope: str
    url: str
    body: dict
    expires: float


class BrowseDocuments:
    def __init__(self, browser: publicbrowse.PublicBrowser, providers: SearchProviders):
        self._browser = browser
        self._providers = providers
        self._documents: OrderedDict[str, Document] = OrderedDict()
        self._initial: InFlight[dict] = InFlight()
        self._fallback_slots = asyncio.Semaphore(4)

    async def browse(self, url: str, *, max_chars: int, scope: str, offset: int = 0,
                     browse_cursor: str | None = None) -> dict:
        target = publicbrowse.public_url(url.strip())
        url = str(target)
        if offset or browse_cursor is not None:
            document = self._documents.get(browse_cursor or "")
            if (not scope or document is None or document.scope != scope or document.url != url
                    or document.expires <= monotonic() or not 0 < offset < len(document.body["markdown"])):
                raise ApiError("invalid_browse_cursor", "正文续读已失效，请重新读取链接", 400)
            return self._slice(document.body, max_chars, offset, browse_cursor)
        extract_limit = MAX_CHARS if scope else max_chars
        fallback_configured = bool(scope) and "deepseek" in self._providers.configured()
        key = (url, max_chars, fallback_configured)
        body = await self._initial.run(scope, key, partial(self._extract, target, extract_limit))
        if scope and len(body["markdown"]) > max_chars:
            self._expire(monotonic())
            if len(self._documents) >= _MAX_DOCUMENTS:
                self._documents.popitem(last=False)
            browse_cursor = token_urlsafe(24)
            self._documents[browse_cursor] = Document(scope, url, body, monotonic() + CURSOR_SECONDS)
        return self._slice(body, max_chars, 0, browse_cursor)

    async def _extract(self, target, extract_limit: int) -> dict:
        try:
            body = await self._browser.fetch(str(target), max_chars=extract_limit)
        except ApiError as exc:
            if exc.code not in _FALLBACK_ERRORS:
                raise
            body = await self._official(target, exc, extract_limit)
        else:
            if body["markdown"].strip():
                body = {**body, "provider": "direct"}
            else:
                no_text = ApiError("browse_no_text", "页面没有可读取的公开正文，请打开原始链接", 422,
                                   detail={"manual_open": True})
                try:
                    body = await self._official(publicbrowse.public_url(body["url"]), no_text, extract_limit)
                except ApiError as exc:
                    if exc is not no_text or not body.get("links"):
                        raise
                    body = {**body, "provider": "direct"}
        return body

    def _expire(self, now: float) -> None:
        while self._documents and next(iter(self._documents.values())).expires <= now:
            self._documents.popitem(last=False)

    async def _official(self, target, direct_error: ApiError, limit: int) -> dict:
        if "deepseek" not in self._providers.configured():
            raise direct_error
        try:
            async with asyncio.timeout(10), self._fallback_slots:
                # Revalidate the exact public target before handing its URL to an external reader.
                await publicbrowse.validated_addresses(target)
                data = await self._providers.fetch(str(target))
        except ApiError as exc:
            if exc.code == "bad_url":
                raise
            raise direct_error from None
        except TimeoutError:
            raise direct_error from None
        markdown = data.get("content")
        if not isinstance(markdown, str) or not markdown.strip():
            raise direct_error
        return {"url": str(target), "title": text(data.get("title"), 300), "markdown": text(markdown, limit),
                "links": [], "truncated": len(markdown) > limit, "content_type": "text/markdown", "provider": "deepseek"}

    @staticmethod
    def _slice(body: dict, max_chars: int, offset: int, token: str | None) -> dict:
        end = offset + max_chars
        more = end < len(body["markdown"])
        return {**body, "markdown": body["markdown"][offset:end], "truncated": body["truncated"] or more,
                "offset": offset, "next_offset": end if more and token else None,
                "browse_cursor": token if more else None}
