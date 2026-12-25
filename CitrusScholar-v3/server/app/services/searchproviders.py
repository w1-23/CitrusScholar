"""Search provider adapters and common result normalization."""
from __future__ import annotations

import asyncio
import html
import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from ..config import Settings
from ..errors import ApiError
from .publicbrowse import public_url

MAX_DEEPSEEK_QUERY = 128
MAX_PROVIDER_BYTES = 2 * 1024 * 1024
_BRAVE_CHINESE = {"zh": "zh-hans", "zh-cn": "zh-hans", "zh-hans": "zh-hans", "zh-tw": "zh-hant", "zh-hant": "zh-hant"}
_TAVILY_CHINESE = {"zh": "zh-cn", "zh-cn": "zh-cn", "zh-hans": "zh-cn", "zh-tw": "zh-tw", "zh-hant": "zh-tw"}
_BRAVE_PERIODS = {1: "pd", 7: "pw", 31: "pm", 365: "py"}


def _language_code(language: str | None, aliases: dict[str, str]) -> str | None:
    if not language:
        return None
    key = language.lower()
    return aliases.get(key) or (key if len(key) == 2 else None)


def _dates(days: int) -> tuple[str, str]:
    now = datetime.now(UTC).date()
    return (now - timedelta(days=days)).isoformat(), now.isoformat()


def text(value: object, limit: int, *, entities: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    val = value[:limit].encode("utf-8", errors="replace").decode("utf-8")
    return html.unescape(val) if entities else val


def _number(value: object) -> int | float | None:
    return value if (type(value) is int and abs(value) <= 10**9) or (type(value) is float and math.isfinite(value)) else None


def _results(provider: str, data: dict, limit: int) -> list[dict]:
    web = data.get("web")
    items = web.get("results") if provider == "brave" and isinstance(web, dict) else data.get("results")
    if not isinstance(items, list):
        return []
    output = []
    seen = set()
    for item in items[:100]:
        if not isinstance(item, dict):
            continue
        raw_url = item.get("url")
        if not isinstance(raw_url, str) or len(raw_url) > 2000:
            continue
        try:
            url = str(public_url(raw_url))
        except ApiError:
            continue
        if url in seen:
            continue
        seen.add(url)
        snippet_field = {"brave": "description", "tavily": "content"}.get(provider, "snippet")
        authority = _number(item.get("authority"))
        output.append({
            "title": text(item.get("title"), 500, entities=True), "url": url,
            "snippet": text(item.get(snippet_field), 2000, entities=True), "summary": text(item.get("summary"), 2000),
            "content": text(item.get("content"), 4000), "site": httpx.URL(url).host,
            "date": text(item.get("page_age") or item.get("published_date") or item.get("date"), 100) or None,
            "authority": authority if authority is not None else text(item.get("authority"), 100) or None,
            "score": _number(item.get("rerank_score") if provider == "deepseek" else item.get("score")),
            "source_type": "web",
        })
        if len(output) >= limit:
            break
    return output


@dataclass(frozen=True, slots=True)
class SearchResult:
    query: str
    results: list[dict]
    provider: str
    filters: dict[str, str] = field(default_factory=dict)

    @property
    def fallback_rank(self) -> tuple[bool, int]:
        return bool(self.results), sum(status == "applied" for status in self.filters.values())

    def public(self) -> dict:
        result = {"query": self.query, "results": self.results}
        if self.filters:
            result["filters"] = self.filters
        return result


class SearchProviders:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        self._settings = settings
        self._transport = transport

    def configured(self) -> tuple[str, ...]:
        settings = self._settings
        return tuple(name for name, key in (("brave", settings.brave_search_key), ("tavily", settings.tavily_key),
                                            ("deepseek", settings.deepseek_key)) if key)

    async def search(self, provider: str, query: str, limit: int, ori_question: str = "", *,
                     language: str | None = None, days: int | None = None) -> SearchResult:
        settings = self._settings
        limit = max(1, min(limit, 20))
        filters = {name: "unsupported" for name, value in (("language", language), ("days", days)) if value is not None}
        if provider == "brave":
            # Brave caps queries at 400 characters and 50 words.
            upstream_query = " ".join(query[:400].split()[:50])
            params = {"q": upstream_query, "count": limit, "text_decorations": "false"}
            if code := _language_code(language, _BRAVE_CHINESE):
                params["search_lang"] = code
                filters["language"] = "applied"
            if days is not None:
                params["freshness"] = _BRAVE_PERIODS.get(days) or "to".join(_dates(days))
                filters.update(days="applied", days_basis="page_age")
            data = await self._json("GET", "https://api.search.brave.com/res/v1/web/search",
                                    headers={"X-Subscription-Token": settings.brave_search_key}, params=params)
        elif provider == "tavily":
            payload = {"query": query, "max_results": limit, "search_depth": "basic"}
            if code := _language_code(language, _TAVILY_CHINESE):
                payload.update(language=code, filter_by_language=True)
                filters["language"] = "applied"
            if days is not None:
                start, end = _dates(days)
                payload.update(start_date=start, end_date=end, filter_by_published_date=True)
                filters.update(days="applied", days_basis="published_date")
            data = await self._json("POST", "https://api.tavily.com/search",
                                    headers={"Authorization": f"Bearer {settings.tavily_key}"}, json=payload)
        else:
            payload = {"query": query[:MAX_DEEPSEEK_QUERY], "count": limit}
            if ori_question:
                payload["ori_question"] = ori_question[:MAX_DEEPSEEK_QUERY]
            data = await self.deepseek_post("/v1/tools/search", payload)
        return SearchResult(query, _results(provider, data, limit), provider, filters)

    async def deepseek_post(self, path: str, payload: dict) -> dict:
        try:
            return await self._json("POST", f"{self._settings.deepseek_base}{path}",
                                    headers={"Authorization": f"Bearer {self._settings.deepseek_key}"}, json=payload)
        except ApiError as exc:
            if exc.status_code == 429:
                raise ApiError("deepseek_quota", "请求达到限额，请稍后再试", 429) from None
            raise ApiError("deepseek_error", "DeepSeek 联网服务暂时不可用", exc.status_code) from None

    async def _json(self, method: str, url: str, *, headers: dict, **kwargs) -> dict:
        headers = {**headers, "Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": self._settings.user_agent}
        try:
            timeout = min(8, self._settings.request_timeout)
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False,
                                             transport=self._transport) as client:
                    async with client.stream(method, url, headers=headers, **kwargs) as response:
                        if response.status_code == 429:
                            raise ApiError("provider_quota", "搜索服务达到限额", 429)
                        if (not response.is_success or response.headers.get("content-encoding", "identity").lower() != "identity"):
                            raise ApiError("provider_unavailable", "搜索服务暂时不可用", 502)
                        data = bytearray()
                        async for chunk in response.aiter_bytes(chunk_size=65536):
                            if len(data) + len(chunk) > MAX_PROVIDER_BYTES:
                                raise ApiError("provider_unavailable", "搜索服务返回的数据无效", 502)
                            data.extend(chunk)
                payload = json.loads(data)
                if not isinstance(payload, dict):
                    raise ValueError("invalid JSON shape")
                return payload
        except (TimeoutError, httpx.TimeoutException):
            raise ApiError("provider_timeout", "搜索服务超时", 504) from None
        except (httpx.HTTPError, ValueError, RecursionError):
            raise ApiError("provider_unavailable", "搜索服务暂时不可用", 502) from None
