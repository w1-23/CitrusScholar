"""Verify the shared gateway contracts with deterministic upstream fixtures."""
import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.errors import ApiError
from app.main import create_app
from app.services import academic, browse_documents, publicbrowse, search_batch
from app.services.academic import Paper
from app.services.publicbrowse import PublicBrowser
from app.services.search_merge import merge
from app.services.searchproviders import SearchResult
from app.services.websearch import WebTools


def test_three_engines_share_deadline_and_merge_in_rank_order(monkeypatch):
    tools = WebTools(load_settings())
    monkeypatch.setattr(tools._providers, "configured", lambda: ("deepseek", "exa", "parallel"))
    monkeypatch.setattr(search_batch, "BATCH_SECONDS", 0.05)
    started = set()
    cancelled = set()
    all_started = asyncio.Event()

    async def fake_search(name, query, count, **filters):
        assert (query, count) == ("citrus", 8)
        started.add(name)
        if len(started) == 3:
            all_started.set()
        await all_started.wait()
        if name == "deepseek":
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.add(name)
        hits = {"parallel": [{"url": "http://docs.example.org/fruit?utm_medium=a", "title": "Fruit"},
                             {"url": "https://doi.org/10.1200/ORCHARD", "title": "Orchard"}],
                "exa": [{"url": "https://docs.example.org/fruit", "snippet": "A longer excerpt"},
                        {"url": "https://other.example.net/paper", "doi": "doi:10.1200/orchard"},
                        {"url": "https://other.example.net/unique", "title": "Unique"}]}
        return SearchResult(query, hits[name], name, {"days": "applied" if name == "exa" else "unsupported"})

    monkeypatch.setattr(tools._providers, "search", fake_search)

    async def run():
        payload = await tools.research.web("desktop:1", query="citrus", page_size=2, days=7)
        assert started == {"parallel", "exa", "deepseek"}
        assert [item["status"] for item in payload["provider_states"]] == ["ok", "ok", "timeout"]
        assert payload["filters"] == {"days": "partial"}
        assert (payload["total"], payload["returned"], payload["remaining"], payload["has_more"]) == (3, 2, 1, True)
        fruit, orchard = payload["results"]
        assert fruit["sources"] == ["parallel", "exa"]
        assert fruit["urls"] == ["http://docs.example.org/fruit?utm_medium=a", "https://docs.example.org/fruit"]
        assert fruit["snippet"] == "A longer excerpt"
        assert orchard["doi"] == "10.1200/orchard" and orchard["sources"] == ["parallel", "exa"]
        cursor = payload["next_cursor"]
        with pytest.raises(ApiError, match="400"):
            await tools.research.web("desktop:2", query=None, cursor=cursor)
        with pytest.raises(ApiError) as invalid:
            await tools.research.web("desktop:1", query="another query", cursor=cursor)
        assert invalid.value.code == "invalid_cursor"
        second = await tools.research.web("desktop:1", query=None, cursor=cursor)
        assert (second["returned"], second["remaining"], second["next_cursor"]) == (1, 0, None)
        assert second["results"][0]["title"] == "Unique"
        assert second == await tools.research.web("desktop:1", query="citrus", cursor=cursor)
        await asyncio.sleep(0)
        assert cancelled == {"deepseek"}

    asyncio.run(run())


def _paper(source, title="An empirical investigation of citrus trees", doi="", url="", **extra):
    return Paper(source, title, extra.pop("authors", ["Li Zhang"]), extra.pop("year", 2025), doi,
                 extra.pop("venue", ""), extra.pop("abstract", ""), url, **extra)


def test_academic_defaults_all_sources_and_merges_identifiers(monkeypatch):
    tools = WebTools(load_settings())
    started = set()
    all_started = asyncio.Event()
    pubmed_url = "https://pubmed.ncbi.nlm.nih.gov/102/"
    europe_url = "https://europepmc.org/article/MED/102"
    papers = {"openalex": [_paper("openalex", doi="HTTPS://DOI.ORG/10.1234/ORCHARD", url="https://openalex.org/W1")],
              "crossref": [_paper("crossref", doi="10.1234/orchard", venue="Horticulture"),
                           _paper("crossref", doi="10.1234/different")],
              "europepmc": [_paper("europepmc", doi="10.1234/orchard", url=europe_url, abstract="A full abstract")],
              "pubmed": [_paper("pubmed", url=pubmed_url, authors=[])]}

    async def fake_search(source, query, count):
        assert (query, count) == ("citrus", 10)
        started.add(source)
        if len(started) == 4:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), 1)
        return papers[source]

    monkeypatch.setattr(academic, "search_provider", fake_search)
    payload = asyncio.run(tools.research.papers("web:session", query="citrus"))
    assert payload["providers"] == list(academic.PROVIDERS)
    assert (payload["total"], payload["page_size"], payload["per_source"]) == (2, 12, 10)
    first, second = payload["results"]
    assert first["doi"] == "10.1234/orchard" and second["doi"] == "10.1234/different"
    assert first["sources"] == list(academic.PROVIDERS)
    assert first["venue"] == "Horticulture" and first["abstract"] == "A full abstract"
    assert first["urls"] == ["https://openalex.org/W1", europe_url, pubmed_url]


def test_metadata_dedup_requires_author_year_and_no_conflicting_strong_ids():
    rows = {"openalex": [_paper("openalex", url="https://openalex.org/W1").public()],
            "crossref": [_paper("crossref", authors=["Different Author"]).public()],
            "europepmc": [_paper("europepmc", url="https://europepmc.org/article/MED/102").public()],
            "pubmed": [_paper("pubmed", url="https://pubmed.ncbi.nlm.nih.gov/103/").public()]}
    result = merge(rows, academic=True)
    assert [record["sources"] for record in result] == [["openalex", "europepmc"], ["crossref"], ["pubmed"]]


def test_fused_rank_rewards_agreement_and_preserves_meaningful_ports():
    result = merge({
        "parallel": [{"url": "https://one.example.org"}, {"url": "https://same.example.org:8443"}],
        "exa": [{"url": "https://same.example.org:443"}, {"url": "https://same.example.org:8443"}],
    })
    assert [hit["url"] for hit in result] == [
        "https://same.example.org:8443", "https://one.example.org", "https://same.example.org:443",
    ]
    assert result[0]["sources"] == ["parallel", "exa"]


def test_cursor_replay_tenant_expiry_and_legacy_bridge(tmp_path, monkeypatch):
    config = replace(load_settings(), runtime_dir=tmp_path, db_path=tmp_path / "gateway.db",
                     bootstrap_admin="", public_web_token="fixture")
    app = create_app(config)
    providers = app.state.services.web._providers
    monkeypatch.setattr(providers, "configured", lambda: ("exa",))
    clock = [0]
    monkeypatch.setattr(search_batch, "monotonic", lambda: clock[0])
    calls = []

    async def fake_search(name, query, count, **kwargs):
        calls.append(query)
        return SearchResult(query, [{"url": f"https://example.com/{i}"} for i in range(4)], name)

    monkeypatch.setattr(providers, "search", fake_search)
    with TestClient(app, client=("127.0.0.1", 1234)) as client:
        path = "/internal/web/search"
        token = {"X-Citrus-Public-Web-Token": "fixture"}
        user = {**token, "X-Citrus-Search-Scope": "user:one"}
        other = {**token, "X-Citrus-Search-Scope": "user:two"}
        body = {"query": "citrus", "limit": 1}
        legacy = client.post(path, headers=token, json=body).json()
        assert legacy["returned"] == 1 and legacy["next_cursor"] is None
        first = client.post(path, headers=user, json=body).json()
        cursor = {"cursor": first["next_cursor"]}
        second = client.post(path, headers=user, json=cursor).json()
        assert first["results"] != second["results"]
        assert second["next_cursor"] == client.post(path, headers=user, json=cursor).json()["next_cursor"]
        assert client.post(path, headers=other, json=cursor).json()["error"]["code"] == "invalid_cursor"
        assert client.post("/internal/web/academic/search", headers=user, json=cursor).json()["error"]["code"] == "invalid_cursor"
        clock[0] = 1800
        assert client.post(path, headers=user, json=cursor).json()["error"]["code"] == "invalid_cursor"
    assert calls == ["citrus", "citrus"]


class _Stream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"A" * 8000 + b"B" * 100


def test_browse_continuation_is_scoped_and_does_not_refetch(monkeypatch):
    async def resolve(url):
        return ("93.184.215.14",)

    calls = []

    def request_handler(request):
        calls.append(request)
        return httpx.Response(200, headers={"content-type": "text/plain"}, stream=_Stream())

    monkeypatch.setattr(publicbrowse, "validated_addresses", resolve)
    browser = PublicBrowser("fixture", transport=httpx.MockTransport(request_handler))
    tools = WebTools(load_settings(), browser=browser)
    url, scope = "https://example.org/page", "desktop:one"
    clock = [0]
    monkeypatch.setattr(browse_documents, "monotonic", lambda: clock[0])

    async def run():
        first = await tools.browse(url, scope=scope, max_chars=8000)
        assert first["markdown"] == "A" * 8000 and first["provider"] == "direct"
        continuation = {"offset": first["next_offset"], "browse_cursor": first["browse_cursor"]}
        wrong_requests = ((url, "desktop:two"), ("https://example.org/other", scope))
        for wrong_url, wrong_scope in wrong_requests:
            with pytest.raises(ApiError) as error:
                await tools.browse(wrong_url, scope=wrong_scope, max_chars=8000, **continuation)
            assert error.value.code == "invalid_browse_cursor"
        second = await tools.browse(url, scope=scope, max_chars=8000, **continuation)
        assert second["markdown"] == "B" * 100 and second["next_offset"] is None
        assert second["truncated"] is False
        clock[0] = 1800
        with pytest.raises(ApiError) as expired:
            await tools.browse(url, scope=scope, max_chars=8000, **continuation)
        assert expired.value.code == "invalid_browse_cursor"

    asyncio.run(run())
    assert len(calls) == 1


def test_browse_official_fallback_and_nonpublic_destinations(monkeypatch):
    def request_handler(request):
        if request.method == "GET":
            assert "authorization" not in request.headers
            if request.headers["host"] == "redirect.example.org":
                return httpx.Response(302, headers={"location": "http://127.0.0.1/"})
            return httpx.Response(403)
        assert str(request.url) == "https://deepseek.example.org/v1/tools/fetch"
        assert request.headers["authorization"] == "Bearer fixture"
        assert json.loads(request.content) == {"url": "https://example.org/page"}
        return httpx.Response(200, json={"title": "Page", "content": "X" * 8100})

    async def resolve(url):
        if url.host == "private.example.org":
            raise ApiError("bad_url", "unavailable", 400)
        return ("93.184.215.14",)

    monkeypatch.setattr(publicbrowse, "validated_addresses", resolve)
    transport = httpx.MockTransport(request_handler)
    settings = replace(load_settings(), deepseek_key="fixture", paid_search_engines=("deepseek",),
                       deepseek_base="https://deepseek.example.org")
    tools = WebTools(settings, browser=PublicBrowser("fixture", transport=transport), transport=transport)

    async def run():
        body = await tools.browse("https://example.org/page", max_chars=8000, scope="desktop:1")
        assert body["provider"] == "deepseek" and body["title"] == "Page" and body["next_offset"] == 8000
        assert body["content_type"] == "text/markdown" and len(body["markdown"]) == 8000
        for url in ("https://127.0.0.1/", "https://private.example.org/", "https://redirect.example.org/"):
            with pytest.raises(ApiError) as invalid:
                await tools.browse(url, max_chars=8000, scope="desktop:1")
            assert invalid.value.code == "bad_url"

    asyncio.run(run())
