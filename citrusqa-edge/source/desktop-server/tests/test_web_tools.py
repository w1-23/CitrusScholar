"""Web tool contracts without any DNS or network calls."""
import asyncio
from dataclasses import replace

import httpx
import pytest

from app.config import load_settings
from app.errors import ApiError
from app.services import publicbrowse
from app.services.free_search import FreeSearch, ProviderFailure
from app.services.publicbrowse import PublicBrowser
from app.services.websearch import WebTools


class BytesStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body


@pytest.mark.parametrize("successful_provider", ["brave", "tavily", "deepseek"])
def test_search_provider_fallback_and_normalization(successful_provider):
    requests = []
    item = {"title": "Orchard &amp; garden", "url": "https://example.org/paper#part", "content": "Public result"}
    duplicate = {"title": "Duplicate", "url": "https://example.org/paper"}

    def handler(request):
        host = request.url.host
        if host == "api.search.brave.com":
            provider = "brave"
            assert request.headers["x-subscription-token"] == "brave-test"
            assert request.url.params["q"] == "citrus orchard"
            data = {"web": {"results": [item, duplicate]}}
        elif host == "api.tavily.com":
            provider = "tavily"
            assert request.headers["authorization"] == "Bearer tavily-test"
            data = {"results": [item, duplicate]}
        else:
            provider = "deepseek"
            assert request.url.path == "/v1/tools/search"
            data = {"results": [{**item, "summary": "DeepSeek excerpt"}, duplicate]}
        requests.append(provider)
        return httpx.Response(200, json=data) if provider == successful_provider else httpx.Response(503)

    settings = replace(load_settings(), brave_search_key="brave-test", tavily_key="tavily-test",
                       deepseek_key="deepseek-test", deepseek_base="https://deepseek.example.org",
                       free_search_engines=(), paid_search_engines=("brave", "tavily", "deepseek"))
    web = WebTools(settings, transport=httpx.MockTransport(handler))
    result = asyncio.run(web.search("citrus orchard", limit=4))
    assert requests == ["brave", "tavily", "deepseek"][:requests.index(successful_provider) + 1]
    assert result.provider == successful_provider
    public = result.public()
    assert public["provider"] == successful_provider
    if requests[:-1]:
        assert public["fallback"] == [{"provider": name, "reason": "transient"} for name in requests[:-1]]
    else:
        assert "fallback" not in public
    assert len(result.results) == 1
    hit = result.results[0]
    assert (hit["title"], hit["url"], hit["source_type"]) == ("Orchard & garden", "https://example.org/paper", "web")
    assert "provider" not in hit
    if successful_provider == "deepseek":
        assert hit["snippet"] == hit["summary"] == "DeepSeek excerpt"


def test_browser_uses_validated_destinations_and_extracts_text(monkeypatch):
    seen = []

    async def resolve(url):
        seen.append(url.host)
        return ("93.184.215.14",) if url.host == "example.org" else ("93.184.215.15",)

    def handler(request):
        assert request.method == "GET"
        assert "authorization" not in request.headers and "cookie" not in request.headers
        if request.headers["host"] == "example.org":
            assert request.url.host == "93.184.215.14"
            assert request.extensions["sni_hostname"] == "example.org"
            return httpx.Response(302, headers={"Location": "https://docs.example.org/guide", "Set-Cookie": "state=none"})
        assert request.url.host == "93.184.215.15"
        assert request.extensions["sni_hostname"] == "docs.example.org"
        body = (b'<title>Citrus guide</title><script>ignored()</script><form><a href="/hidden">not text</a></form>'
                b'<main><p>Citrus &amp; fruit</p><a href="/more#one"></a><a href="/more#two"></a>'
                b'<a href="mailto:hello@example.org"></a><a href="https://public.example.org/resource"></a></main>')
        return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, stream=BytesStream(body))

    monkeypatch.setattr(publicbrowse, "validated_addresses", resolve)
    browser = PublicBrowser("test", transport=httpx.MockTransport(handler))
    got = asyncio.run(browser.fetch("https://example.org/start", max_chars=1000))
    assert seen == ["example.org", "docs.example.org"]
    assert got == {"url": "https://docs.example.org/guide", "title": "Citrus guide", "markdown": "Citrus & fruit",
                   "truncated": False, "content_type": "text/html",
                   "links": ["https://docs.example.org/more", "https://public.example.org/resource"]}


@pytest.mark.parametrize("media_type,expected_code", [("text/plain", ""), ("application/octet-stream", "browse_unsupported_type")])
def test_browser_stream_limits_and_media_type(monkeypatch, media_type, expected_code):
    async def resolve(url):
        return ("93.184.215.14",)

    monkeypatch.setattr(publicbrowse, "validated_addresses", resolve)
    monkeypatch.setattr(publicbrowse, "MAX_BYTES", 10)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, headers={"Content-Type": media_type}, stream=BytesStream(b"a" * 14)))
    browser = PublicBrowser("test", transport=transport)
    if expected_code:
        with pytest.raises(ApiError) as excinfo:
            asyncio.run(browser.fetch("https://example.org/guide", max_chars=20))
        assert excinfo.value.code == expected_code
    else:
        out = asyncio.run(browser.fetch("https://example.org/guide", max_chars=20))
        assert out["markdown"] == "a" * 10
        assert out["truncated"]


def test_browse_blank_page_without_configured_fallback(monkeypatch):
    target = "https://example.org/guide"
    seen = []

    async def resolve(url):
        assert str(url) == target
        return ("93.184.215.14",)

    def handler(request):
        assert request.method == "GET" and request.url.host == "93.184.215.14"
        seen.append(request)
        return httpx.Response(200, headers={"Content-Type": "text/html"}, stream=BytesStream(b"<script>ignored</script>"))

    monkeypatch.setattr(publicbrowse, "validated_addresses", resolve)
    transport = httpx.MockTransport(handler)
    browser = PublicBrowser("test", transport=transport)
    settings = replace(load_settings(), deepseek_key="fixture", paid_search_engines=())
    tools = WebTools(settings, browser=browser, transport=transport)
    with pytest.raises(ApiError) as failure:
        asyncio.run(tools.browse(target, max_chars=1000))
    assert failure.value.code == "browse_no_text"
    assert failure.value.detail["error"]["detail"] == {"manual_open": True}
    assert len(seen) == 1


def test_legacy_fetch_uses_pinned_destination_and_preserves_shape(monkeypatch):
    target = "https://example.org/guide"

    async def resolve(url):
        assert str(url) == target
        return ("93.184.215.14",)

    def handler(request):
        assert request.method == "GET" and request.url.host == "93.184.215.14"
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, stream=BytesStream(b"Public text"))

    monkeypatch.setattr(publicbrowse, "validated_addresses", resolve)
    browser = PublicBrowser("test", transport=httpx.MockTransport(handler))
    settings = replace(load_settings(), deepseek_key="fixture", paid_search_engines=("deepseek",))
    out = asyncio.run(WebTools(settings, browser=browser).deepseek_fetch(target, max_chars=1000))
    assert out == {"url": target, "title": "", "markdown": "Public text", "truncated": False}


def test_free_provider_default_fallback_filters_and_cooldown(monkeypatch):
    requests = []
    hits = [
        {"url": "https://child.example.net/blocked", "publishedAt": "2026-11-25"},
        {"url": "http://127.0.0.1/hidden", "publishedAt": "2026-11-25"},
        {"url": "https://example.org/undated"},
        {"url": "https://example.org/paper#part", "publishedAt": "2026-11-25T10:00:00Z"},
        {"url": "https://example.org/paper", "publishedAt": "2026-11-27"},
    ]

    async def search(self, provider, query, limit):
        assert query in {"citrus orchard", "citrus orchard research"}
        requests.append(provider)
        if provider == "parallel":
            raise ProviderFailure("transient", rate_limited=True, cooldown=60)
        return {"results": hits}

    monkeypatch.setattr(FreeSearch, "search", search)
    monkeypatch.setattr("app.services.free_search.shutil.which", lambda _: "/mock/node")
    monkeypatch.setattr("app.services.searchproviders._dates", lambda _: ("2026-11-20", "2026-11-29"))
    settings = replace(load_settings(), deepseek_key="fixture", tavily_key="fixture", brave_search_key="fixture",
                       paid_search_engines=(), free_search_engines=("parallel", "exa", "unknown"),
                       parallel_search_enabled=True, search_blocked_domains=("https://www.example.net",))
    web = WebTools(settings, transport=httpx.MockTransport(lambda _: pytest.fail("Paid providers require opt-in")))

    async def run():
        for query in ("citrus orchard", "citrus orchard", "citrus orchard research"):
            hit = await web.search(query, language="zh-CN", days=9)
            assert hit.provider == "exa"
            assert hit.public()["fallback"] == [{"provider": "parallel", "reason": "transient"}]
            assert hit.filters == {"language": "unsupported", "days": "applied", "days_basis": "published_date"}
            assert [item["url"] for item in hit.results] == ["https://example.org/paper"]
        with pytest.raises(ApiError) as failure:
            await web.deepseek_search("citrus orchard", limit=1, ori_question="")
        assert failure.value.code == "deepseek_unconfigured"

    asyncio.run(run())
    assert requests == ["parallel", "exa", "exa"]


def test_dns_requires_all_addresses_to_be_public(monkeypatch):
    import socket

    async def check():
        async def resolve(host, port, **kwargs):
            assert host == "example.org."
            assert port == 443
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.215.14", port)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.10", port)),
            ]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        with pytest.raises(ApiError) as excinfo:
            await publicbrowse.validated_addresses(httpx.URL("https://example.org/"))
        assert excinfo.value.code == "bad_url"

    asyncio.run(check())


@pytest.mark.parametrize("provider,expected", [
    ("brave", {"language": "applied", "days": "applied", "days_basis": "page_age"}),
    ("tavily", {"language": "applied", "days": "applied", "days_basis": "published_date"}),
    ("deepseek", {"language": "unsupported", "days": "unsupported"}),
])
def test_search_filters_report_what_selected_provider_applied(monkeypatch, provider, expected):
    import json

    monkeypatch.setattr("app.services.searchproviders._dates", lambda days: ("2026-11-20", "2026-11-29"))
    hit = {"title": "Paper", "url": "https://example.org/paper"}

    def handler(request):
        if provider == "brave":
            assert request.url.params["search_lang"] == "zh-hant"
            assert request.url.params["freshness"] == "2026-11-20to2026-11-29"
            return httpx.Response(200, json={"web": {"results": [hit]}})
        payload = json.loads(request.content)
        if provider == "tavily":
            assert payload["language"] == "zh-tw" and payload["filter_by_language"] is True
            assert payload["start_date"] == "2026-11-20" and payload["end_date"] == "2026-11-29"
            assert payload["filter_by_published_date"] is True
        else:
            assert set(payload) == {"query", "count"}
        return httpx.Response(200, json={"results": [hit]})

    settings = replace(load_settings(), brave_search_key="test" if provider == "brave" else "",
                       tavily_key="test" if provider == "tavily" else "",
                       deepseek_key="test" if provider == "deepseek" else "",
                       free_search_engines=(), paid_search_engines=(provider,))
    web = WebTools(settings, transport=httpx.MockTransport(handler))
    result = asyncio.run(web.search("citrus", language="zh-TW", days=9)).public()
    assert result["filters"] == expected
    assert len(result["results"]) == 1 and result["provider"] == provider


def test_pdf_requires_manual_open_without_consuming_body(monkeypatch):
    monkeypatch.setattr(publicbrowse.pdf_text, "available", lambda: False)

    class UnreadStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("PDF body must not be consumed")
            yield b""

    async def resolve(url):
        return ("93.184.215.14",)

    def handler(request):
        assert "application/pdf" in request.headers["accept"]
        return httpx.Response(200, headers={"Content-Type": "application/pdf"}, stream=UnreadStream())

    monkeypatch.setattr(publicbrowse, "validated_addresses", resolve)
    browser = PublicBrowser("test", transport=httpx.MockTransport(handler))
    with pytest.raises(ApiError) as excinfo:
        asyncio.run(browser.fetch("https://example.org/paper.pdf", max_chars=1000))
    assert excinfo.value.status_code == 415
    assert excinfo.value.code == "browse_pdf_unsupported"
    assert excinfo.value.detail["error"]["detail"] == {"manual_open": True}
