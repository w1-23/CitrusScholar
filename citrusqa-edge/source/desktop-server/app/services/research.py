"""Gateway search orchestration shared by Desktop and protected Web routes."""
from __future__ import annotations

import asyncio
from functools import partial

from ..errors import ApiError
from . import academic
from .inflight import InFlight
from .search_batch import SearchPages, collect
from .search_merge import merge
from .searchproviders import SearchProviders

WEB_PROVIDERS = ("parallel", "exa", "deepseek")


def _query(text: str | None) -> str:
    if not text or not (text := text.strip()):
        raise ApiError("empty_query", "检索内容不能为空", 400)
    return text


def _provided(**parameters) -> dict:
    return {key: value for key, value in parameters.items() if value is not None}


def _status(name: str, hits: list[dict], **extra) -> dict:
    return {"provider": name, "status": "ok" if hits else "empty", "count": len(hits), **extra}


class Research:
    def __init__(self, providers: SearchProviders) -> None:
        self._providers = providers
        self._pages = SearchPages()
        self._initial: InFlight[tuple[dict, list[dict]]] = InFlight()
        self._web_slots = asyncio.Semaphore(24)
        self._academic_slots = asyncio.Semaphore(24)

    def web_available(self) -> bool:
        return any(name in WEB_PROVIDERS for name in self._providers.configured())

    async def web(self, scope: str, *, query: str | None, cursor: str | None = None, per_engine: int | None = None,
                  page_size: int | None = None, limit: int | None = None, language: str | None = None,
                  days: int | None = None) -> dict:
        size = page_size if page_size is not None else limit
        query = _query(query) if query is not None else None
        supplied = _provided(query=query, page_size=size, per_engine=per_engine, language=language, days=days)
        partition = (scope, "web")
        if cursor is not None:
            return self._next(cursor, partition, supplied)
        query = _query(query)
        size = size or 12
        per_engine = per_engine or 8
        configured = self._providers.configured()
        providers = tuple(name for name in WEB_PROVIDERS if name in configured)
        key = ("web", query, providers, per_engine, size, language, days)
        payload, results = await self._initial.run(
            scope, key, partial(self._web_results, providers, query, per_engine, language, days),
        )
        supplied.update(query=query, per_engine=per_engine, page_size=size)
        return self._first(partition, supplied, payload, results, size)

    async def _web_results(self, providers: tuple[str, ...], query: str, per_engine: int,
                           language: str | None, days: int | None) -> tuple[dict, list[dict]]:
        calls = {name: partial(self._providers.search, name, query, per_engine, language=language, days=days)
                 for name in providers}
        results, failed = await collect(calls, slots=self._web_slots)
        states = []
        for name in WEB_PROVIDERS:
            if name in results:
                result = results[name]
                states.append(_status(name, result.results, filters=result.filters))
            else:
                states.append({"provider": name, "count": 0, **failed.get(name, {
                    "status": "unconfigured", "reason": "configuration",
                })})
        if not results:
            detail = {"provider_states": states}
            if not calls:
                raise ApiError("search_unconfigured", "服务器尚未配置联网搜索", 503, detail=detail)
            if all(item["status"] == "timeout" for item in failed.values()):
                raise ApiError("search_timeout", "联网搜索超时", 504, detail=detail)
            if any(item.get("reason") in {"quota", "rate_limit"} for item in failed.values()):
                raise ApiError("search_quota", "联网搜索暂时达到限额，请稍后再试", 429, detail=detail)
            raise ApiError("search_unavailable", "联网搜索暂时不可用", 502, detail=detail)
        names = tuple(results)
        primary = max(results.values(), key=lambda item: item.fallback_rank)
        filters = dict(primary.filters)
        for name, flag in primary.filters.items():
            if name in {"language", "days"} and any(item.results and item.filters.get(name) != flag for item in results.values()):
                filters[name] = "partial"
                if name == "days":
                    filters.pop("days_basis", None)
        payload = {"query": query, "provider": primary.provider, "providers": list(names), "provider_states": states,
                   "per_engine": per_engine}
        if filters:
            payload["filters"] = filters
        fallback = [{"provider": item["provider"], "reason": item.get("reason", item["status"])}
                    for item in states if item["status"] in {"empty", "error", "timeout"} and item["provider"] != primary.provider]
        if fallback:
            payload["fallback"] = fallback
        return payload, merge({name: result.results for name, result in results.items()})

    async def papers(self, scope: str, *, query: str | None, cursor: str | None = None, per_source: int | None = None,
                     page_size: int | None = None, limit: int | None = None, providers: str | list[str] | None = None) -> dict:
        sources = academic.parse_providers(providers) if providers is not None else None
        query = _query(query) if query is not None else None
        count = per_source if per_source is not None else limit
        size = page_size if page_size is not None else (min(25, limit * 2) if limit is not None and per_source is None else None)
        supplied = _provided(query=query, providers=sources, per_source=count, page_size=size)
        partition = (scope, "academic")
        if cursor is not None:
            return self._next(cursor, partition, supplied)
        query = _query(query)
        sources = sources or academic.PROVIDERS
        count = count or 10
        size = size or 12
        key = ("academic", query, sources, count, size)
        payload, results = await self._initial.run(scope, key, partial(self._paper_results, sources, query, count))
        supplied.update(query=query, providers=sources, per_source=count, page_size=size)
        return self._first(partition, supplied, payload, results, size)

    async def _paper_results(self, sources: tuple[str, ...], query: str, count: int) -> tuple[dict, list[dict]]:
        calls = {name: partial(academic.search_provider, name, query, count) for name in sources}
        results, failed = await collect(calls, slots=self._academic_slots)
        groups = {name: [paper.public() for paper in papers] for name, papers in results.items()}
        states = [_status(name, groups[name]) if name in groups else {"provider": name, "count": 0, **failed[name]}
                  for name in sources]
        if not results:
            timeout = all(item["status"] == "timeout" for item in failed.values())
            raise ApiError("academic_unavailable", "学术检索暂时不可用", 504 if timeout else 502,
                           detail={"provider_states": states})
        payload = {"query": query, "providers": list(sources), "provider_states": states, "per_source": count}
        return payload, merge(groups, academic=True)

    def _first(self, partition: tuple[str, str], supplied: dict, payload: dict, results: list[dict], size: int) -> dict:
        if not partition[0]:
            # Older trusted internal callers can get an initial page with no end-user scope.
            total = len(results)
            return {**payload, "results": results[:size], "total": total, "returned": min(total, size),
                    "remaining": max(0, total - size), "page_size": size, "next_cursor": None, "has_more": False}
        return self._pages.first(partition, supplied, payload, results, size)

    def _next(self, cursor: str, partition: tuple[str, str], supplied: dict) -> dict:
        if not partition[0]:
            raise ApiError("invalid_cursor", "检索游标无效或已过期，请重新检索", 400)
        return self._pages.next(cursor, partition, supplied)
