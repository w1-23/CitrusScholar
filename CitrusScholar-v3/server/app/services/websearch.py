"""Orchestrate web search fallback and bounded public page reading."""
from __future__ import annotations

import asyncio

import httpx

from ..config import Settings
from ..errors import ApiError
from .publicbrowse import PublicBrowser, public_url, validated_addresses
from .searchproviders import SearchProviders, SearchResult, text


class WebTools:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None,
                 browser: PublicBrowser | None = None):
        self._providers = SearchProviders(settings, transport=transport)
        self._browser = browser if browser is not None else PublicBrowser(settings.user_agent)
        self._slots = asyncio.Semaphore(8)
        self._fetch_slots = asyncio.Semaphore(8)

    def capabilities(self) -> dict:
        return {"search": {"available": bool(self._providers.configured())}, "browse": {"available": True}}

    async def search(self, query: str, *, limit: int = 10, language: str | None = None,
                     days: int | None = None) -> SearchResult:
        query = self._query(query)
        providers = self._providers.configured()
        if not providers:
            raise ApiError("search_unconfigured", "服务器尚未配置联网搜索", 503)
        best = None
        throttled = False
        try:
            async with asyncio.timeout(25), self._slots:
                for provider in providers:
                    try:
                        result = await self._providers.search(provider, query, limit, language=language, days=days)
                        if result.results and "unsupported" not in result.filters.values():
                            return result
                        if best is None or result.fallback_rank > best.fallback_rank:
                            best = result
                    except ApiError as exc:
                        throttled |= exc.status_code == 429
        except TimeoutError:
            if best is None:
                raise ApiError("search_timeout", "联网搜索超时", 504) from None
        if best is not None:
            return best
        if throttled:
            raise ApiError("search_quota", "联网搜索暂时达到限额，请稍后再试", 429)
        raise ApiError("search_unavailable", "联网搜索暂时不可用", 502)

    async def deepseek_search(self, query: str, *, limit: int, ori_question: str) -> SearchResult:
        self._require_deepseek()
        try:
            async with asyncio.timeout(12), self._slots:
                return await self._providers.search("deepseek", self._query(query), limit, ori_question)
        except TimeoutError:
            raise ApiError("search_timeout", "联网搜索超时", 504) from None

    @staticmethod
    def _query(query: str) -> str:
        query = query.strip()
        if not query:
            raise ApiError("empty_query", "检索内容不能为空", 400)
        return query[:500]

    def _require_deepseek(self) -> None:
        if "deepseek" not in self._providers.configured():
            raise ApiError("deepseek_unconfigured", "服务器未配置 DeepSeek 联网服务", 503)

    async def browse(self, url: str, *, max_chars: int) -> dict:
        result = await self._browser.fetch(url, max_chars=max_chars)
        # Delegate only an already fetched public HTTPS page, never a rejected
        # URL, failed hop, download, or query-bearing URL. Prefer local content.
        final = public_url(result["url"])
        if ("deepseek" in self._providers.configured() and not result["markdown"].strip() and not result["truncated"]
                and final.scheme == "https" and not final.query
                and result["content_type"] in {"text/html", "application/xhtml+xml"}
                and final == public_url(url.strip())):
            try:
                fallback = await self.deepseek_fetch(str(final), max_chars=max_chars)
            except ApiError:
                pass
            else:
                title = fallback["title"] or result["title"]
                fallback_body = fallback["markdown"].strip()
                remaining = fallback_body[len(title):].strip() if title and fallback_body[:len(title)].casefold() == title.casefold() else fallback_body
                # A remote reader may give us the app shell's noscript message.
                if remaining and remaining.casefold().rstrip(".!") not in {
                    "you need to enable javascript to run this app", "please enable javascript to continue",
                }:
                    return {**result, **fallback, "title": title}
        if not result["markdown"].strip() and not result.get("links"):
            raise ApiError("browse_no_text", "页面没有可读取的公开正文，请打开原始链接", 422,
                           detail={"manual_open": True})
        return result

    async def deepseek_fetch(self, url: str, *, max_chars: int) -> dict:
        target = public_url(url.strip())
        self._require_deepseek()
        try:
            async with asyncio.timeout(12), self._fetch_slots:
                async with asyncio.timeout(4):
                    await validated_addresses(target)
                data = await self._providers.deepseek_post("/v1/tools/fetch", {"url": str(target)})
        except TimeoutError:
            raise ApiError("browse_timeout", "网页读取超时", 504) from None
        raw_text = data.get("content")
        content = text(raw_text, max_chars)
        return {"url": str(target), "title": text(data.get("title"), 300), "markdown": content,
                "truncated": isinstance(raw_text, str) and len(raw_text) > len(content)}
