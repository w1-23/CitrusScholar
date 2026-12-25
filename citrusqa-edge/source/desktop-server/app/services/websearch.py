"""Orchestrate web search fallback and bounded public page reading."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx

from ..config import Settings
from ..errors import ApiError
from .browse_documents import BrowseDocuments
from .free_search import ProviderFailure
from .publicbrowse import PublicBrowser, public_url
from .research import Research
from .searchproviders import SearchProviders, SearchResult


class WebTools:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None,
                 browser: PublicBrowser | None = None):
        self._providers = SearchProviders(settings, transport=transport)
        self.research = Research(self._providers)
        self._documents = BrowseDocuments(browser if browser is not None else PublicBrowser(settings.user_agent), self._providers)
        self._slots = asyncio.Semaphore(8)

    def capabilities(self) -> dict:
        return {"search": {"available": self.research.web_available()}, "browse": {"available": True}}

    async def search(self, query: str, *, limit: int = 10, language: str | None = None,
                     days: int | None = None) -> SearchResult:
        query = self._query(query)
        providers = self._providers.configured()
        if not providers:
            raise ApiError("search_unconfigured", "服务器尚未配置联网搜索", 503)
        best = None
        failures = []
        attempted = []
        try:
            async with asyncio.timeout(25), self._slots:
                for provider in providers:
                    try:
                        result = await self._providers.search(provider, query, limit, language=language, days=days)
                        if result.results and "unsupported" not in result.filters.values():
                            return replace(result, fallback=tuple(attempted))
                        attempted.append({"provider": provider, "reason": "unsupported_filters" if result.results else "empty"})
                        if best is None or result.fallback_rank > best.fallback_rank:
                            best = result
                    except ApiError as exc:
                        failures.append(exc.status_code)
                        category = exc.category if isinstance(exc, ProviderFailure) else exc.code
                        attempted.append({"provider": provider, "reason": category})
        except TimeoutError:
            if best is None:
                raise ApiError("search_timeout", "联网搜索超时", 504) from None
        if best is not None:
            return replace(best, fallback=tuple(item for item in attempted if item["provider"] != best.provider))
        if 429 in failures:
            raise ApiError("search_quota", "联网搜索暂时达到限额，请稍后再试", 429)
        if failures and all(status == 504 for status in failures):
            raise ApiError("search_timeout", "联网搜索超时", 504)
        raise ApiError("search_unavailable", "联网搜索暂时不可用", 502)

    async def deepseek_search(self, query: str, *, limit: int, ori_question: str) -> SearchResult:
        self._require_deepseek()
        try:
            async with asyncio.timeout(12), self._slots:
                return await self._providers.search("deepseek", self._query(query), limit, ori_question)
        except TimeoutError:
            raise ApiError("search_timeout", "联网搜索超时", 504) from None
        except ApiError as exc:
            if exc.status_code == 429:
                raise ApiError("deepseek_quota", "请求达到限额，请稍后再试", 429) from None
            raise ApiError("deepseek_error", "DeepSeek 联网服务暂时不可用", exc.status_code) from None

    @staticmethod
    def _query(query: str) -> str:
        query = query.strip()
        if not query:
            raise ApiError("empty_query", "检索内容不能为空", 400)
        return query[:500]

    def _require_deepseek(self) -> None:
        if "deepseek" not in self._providers.configured():
            raise ApiError("deepseek_unconfigured", "服务器未配置 DeepSeek 联网服务", 503)

    async def browse(self, url: str, *, max_chars: int, scope: str = "", offset: int = 0,
                     browse_cursor: str | None = None) -> dict:
        return await self._documents.browse(url, max_chars=max_chars, scope=scope, offset=offset, browse_cursor=browse_cursor)

    async def deepseek_fetch(self, url: str, *, max_chars: int) -> dict:
        target = public_url(url.strip())
        self._require_deepseek()
        result = await self.browse(str(target), max_chars=max_chars)
        return {key: result[key] for key in ("url", "title", "markdown", "truncated")}
