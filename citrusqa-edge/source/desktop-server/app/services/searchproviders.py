"""Search provider adapters and common result normalization."""
from __future__ import annotations

import asyncio
import html
import json
import math
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from time import monotonic

import httpx

from ..config import Settings
from ..errors import ApiError
from .free_search import FREE_ENGINES, FreeSearch, ProviderFailure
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


def _date_in_range(value: object, start: str, end: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value).date()
        day = parsed.isoformat()
    except ValueError:
        return False
    return start <= day <= end


def _blocked_host(host: str, domains: tuple[str, ...]) -> bool:
    host = host.removeprefix("www.")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _blocked_domains(values: tuple[str, ...]) -> tuple[str, ...]:
    domains = []
    for value in values:
        try:
            host = public_url(value if "://" in value else f"https://{value}").raw_host.decode("ascii")
        except ApiError:
            continue
        domains.append(host.removeprefix("www."))
    return tuple(dict.fromkeys(domains))


def _retry_delay(value: str, default: int) -> float:
    if not value:
        return default
    try:
        seconds = int(value) if value.isascii() and value.isdigit() else (
            parsedate_to_datetime(value) - datetime.now(UTC)
        ).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return default
    return min(604800, max(5, seconds))


def _results(provider: str, data: dict, limit: int, domains: tuple[str, ...]) -> list[dict]:
    web = data.get("web")
    items = web.get("results") if provider == "brave" and isinstance(web, dict) else data.get("results")
    if not isinstance(items, list):
        raise ProviderFailure("invalid-response")
    field = {"brave": "description", "tavily": "content"}.get(provider, "snippet")
    output = []
    seen = set()
    for item in items[:100]:
        if not isinstance(item, dict):
            continue
        raw_url = item.get("url")
        if not isinstance(raw_url, str) or len(raw_url) > 2000:
            continue
        try:
            validated = public_url(raw_url)
        except ApiError:
            continue
        url = str(validated)
        if url in seen or _blocked_host(validated.raw_host.decode("ascii"), domains):
            continue
        seen.add(url)
        authority = _number(item.get("authority"))
        published = (item.get("page_age") or item.get("published_date") or item.get("publish_date")
                     or item.get("publishedAt") or item.get("date"))
        summary = text(item.get("summary"), 2000)
        snippet = text(item.get(field), 2000, entities=True)
        output.append({
            "title": text(item.get("title"), 500, entities=True), "url": url,
            "snippet": snippet if snippet.strip() else summary, "summary": summary,
            "content": text(item.get("content"), 4000), "site": validated.host,
            "date": text(published, 100) or None,
            "authority": authority if authority is not None else text(item.get("authority"), 100) or None,
            "score": _number(item.get("rerank_score") if provider == "deepseek" else item.get("score")),
            "source_type": "web",
            **({"doi": text(item["doi"], 500)} if isinstance(item.get("doi"), str) else {}),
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
    fallback: tuple[dict[str, str], ...] = ()

    @property
    def fallback_rank(self) -> tuple[bool, int]:
        return bool(self.results), sum(status == "applied" for status in self.filters.values())

    def public(self) -> dict:
        result = {"query": self.query, "results": self.results, "provider": self.provider}
        if self.fallback:
            result["fallback"] = list(self.fallback)
        if self.filters:
            result["filters"] = self.filters
        return result


class SearchProviders:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        self._settings = settings
        self._transport = transport
        self._domains = _blocked_domains(settings.search_blocked_domains)
        self._free = FreeSearch(settings.search_node, self._domains, settings.request_timeout)
        self._cooldowns: dict[str, tuple[float, str, bool]] = {}
        self._cache: OrderedDict[tuple, tuple[float, SearchResult]] = OrderedDict()
        self._engine_slots = {name: asyncio.Semaphore(2) for name in (*FREE_ENGINES, "brave", "tavily", "deepseek")}

    def configured(self) -> tuple[str, ...]:
        settings = self._settings
        free = tuple(
            name for name in settings.free_search_engines
            if self._free.available and name in FREE_ENGINES and (name != "parallel" or settings.parallel_search_enabled)
        )
        credentials = {"brave": settings.brave_search_key, "tavily": settings.tavily_key, "deepseek": settings.deepseek_key}
        return tuple(dict.fromkeys((*free, *(name for name in settings.paid_search_engines if credentials.get(name)))))

    async def search(self, provider: str, query: str, limit: int, ori_question: str = "", *,
                     language: str | None = None, days: int | None = None) -> SearchResult:
        if provider not in self.configured():
            raise ProviderFailure("configuration")
        key = (provider, query, limit, ori_question, language, days)
        async with self._engine_slots[provider]:
            cached = self._cache.pop(key, None)
            if cached and cached[0] > monotonic():
                self._cache[key] = cached
                return cached[1]
            until, category, rate_limited = self._cooldowns.get(provider, (0, "", False))
            if until > monotonic():
                raise ProviderFailure(category, rate_limited=rate_limited)
            self._cooldowns.pop(provider, None)
            try:
                result = await self._search(provider, query, limit, ori_question, language, days)
                if result.results:
                    self._cache[key] = (monotonic() + 300, result)
                    if len(self._cache) > 50:
                        self._cache.popitem(last=False)
                return result
            except ProviderFailure as exc:
                if exc.cooldown:
                    until = float("inf") if exc.cooldown == -1 else monotonic() + exc.cooldown
                    if until >= self._cooldowns.get(provider, (0, "", False))[0]:
                        self._cooldowns[provider] = (until, exc.category, exc.status_code == 429)
                raise

    async def _search(self, provider: str, query: str, limit: int, ori_question: str,
                      language: str | None, days: int | None) -> SearchResult:
        settings = self._settings
        limit = max(1, min(limit, 20))
        filters = {name: "unsupported" for name, value in (("language", language), ("days", days)) if value is not None}
        if provider in FREE_ENGINES:
            data = await self._free.search(provider, query, limit)
            if days is not None:
                start, end = _dates(days)
                dated = [item for item in data["results"] if isinstance(item, dict)
                         and _date_in_range(item.get("publishedAt"), start, end)]
                filtered = _results(provider, {"results": dated}, limit, self._domains)
                if filtered:
                    filters.update(days="applied", days_basis="published_date")
                    return SearchResult(query, filtered, provider, filters)
        elif provider == "brave":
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
            data = await self._json("POST", f"{settings.deepseek_base}/v1/tools/search",
                                    headers={"Authorization": f"Bearer {settings.deepseek_key}"}, json=payload)
        return SearchResult(query, _results(provider, data, limit, self._domains), provider, filters)

    async def fetch(self, url: str) -> dict:
        settings = self._settings
        async with self._engine_slots["deepseek"]:
            return await self._json("POST", f"{settings.deepseek_base}/v1/tools/fetch",
                                    headers={"Authorization": f"Bearer {settings.deepseek_key}"}, json={"url": url})

    async def _json(self, method: str, url: str, *, headers: dict, **kwargs) -> dict:
        headers = {**headers, "Accept": "application/json", "Accept-Encoding": "identity",
                   "User-Agent": self._settings.user_agent}
        try:
            timeout = min(8, self._settings.request_timeout)
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False,
                                             transport=self._transport) as client:
                    async with client.stream(method, url, headers=headers, **kwargs) as response:
                        status = response.status_code
                        if status in {401, 403}:
                            raise ProviderFailure("auth", cooldown=-1)
                        if status == 402:
                            raise ProviderFailure("quota", cooldown=_retry_delay(response.headers.get("retry-after", ""), 2700))
                        if status == 429:
                            raise ProviderFailure("transient", rate_limited=True,
                                                  cooldown=_retry_delay(response.headers.get("retry-after", ""), 60))
                        if status >= 500:
                            raise ProviderFailure("transient", cooldown=_retry_delay(response.headers.get("retry-after", ""), 15))
                        if not response.is_success or response.headers.get("content-encoding", "identity").lower() != "identity":
                            raise ProviderFailure("invalid-response")
                        data = bytearray()
                        async for chunk in response.aiter_bytes(chunk_size=65536):
                            if len(data) + len(chunk) > MAX_PROVIDER_BYTES:
                                raise ProviderFailure("invalid-response")
                            data.extend(chunk)
                payload = json.loads(data)
                if not isinstance(payload, dict):
                    raise ValueError("invalid JSON shape")
                return payload
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderFailure("timeout", cooldown=15) from None
        except httpx.HTTPError:
            raise ProviderFailure("transient", cooldown=15) from None
        except (ValueError, RecursionError):
            raise ProviderFailure("invalid-response") from None
