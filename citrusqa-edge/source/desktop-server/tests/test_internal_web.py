from dataclasses import replace

from fastapi.testclient import TestClient

from app.config import load_settings
from app.main import create_app
from app.services import academic
from app.services.searchproviders import SearchResult


def test_internal_web_routes_require_direct_loopback_and_dedicated_token(tmp_path, monkeypatch):
    settings = replace(load_settings(), runtime_dir=tmp_path, db_path=tmp_path / "gateway.db",
                       bootstrap_admin="", public_web_token="desktop-bridge-fixture")
    app = create_app(settings)
    web = app.state.services.web

    async def search(provider, query, limit, *, language, days):
        assert (provider, query, limit, language, days) == ("exa", "citrus", 8, "en", 7)
        return SearchResult(query, [{"title": "Citrus", "url": "https://example.com"}], provider)

    monkeypatch.setattr(web._providers, "configured", lambda: ("exa",))
    monkeypatch.setattr(web._providers, "search", search)
    body = {"query": "citrus", "limit": 2, "language": "en", "days": 7}
    token = {"X-Citrus-Public-Web-Token": settings.public_web_token}
    path = "/internal/web/search"
    with TestClient(app, client=("127.0.0.1", 1234)) as local:
        assert local.post(path, json=body).status_code == 401
        assert local.post(path, json=body, headers={"X-Web-Internal-Token": settings.public_web_token}).status_code == 401
        assert local.post(path, json=body, headers={**token, "X-Forwarded-For": "127.0.0.1"}).status_code == 403
        response = local.post(path, json=body, headers=token)
        assert response.status_code == 200 and response.json()["provider"] == "exa"
        invalid = local.post("/internal/web/browse", json={"url": "http://127.0.0.1/"}, headers=token)
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "bad_url"
        assert path not in local.get("/openapi.json").json()["paths"]
    with TestClient(app, client=("198.51.100.40", 1234)) as remote:
        assert remote.post(path, json=body, headers=token).status_code == 403


def test_bridge_reuses_model_tiers_and_academic_providers(tmp_path, monkeypatch):
    settings = replace(load_settings(), runtime_dir=tmp_path, db_path=tmp_path / "gateway.db",
                       bootstrap_admin="", public_web_token="bridge-fixture", upstream_key="model-fixture")
    app = create_app(settings)
    upstream = app.state.services.upstream
    tier = upstream.tier(settings.default_tier)
    token = {"X-Citrus-Public-Web-Token": settings.public_web_token}

    async def stream(selected, payload, *, session):
        assert selected == tier.tier_id
        assert payload["max_tokens"] == tier.max_output_tokens
        assert session == "web-conversation"
        yield b"data: [DONE]\n\n"

    academic_calls = []

    async def search(provider, query, limit):
        assert (query, limit) == ("citrus pests", 25)
        academic_calls.append(provider)
        return []

    monkeypatch.setattr(upstream, "complete", stream)
    monkeypatch.setattr(academic, "search_provider", search)
    with TestClient(app, client=("127.0.0.1", 1234)) as client:
        assert client.get("/internal/web/model/catalog").status_code == 401
        catalog = client.get("/internal/web/model/catalog", headers=token).json()
        assert catalog == {"default_tier": tier.tier_id, "models": upstream.catalog()["models"]}
        body = {"model": tier.tier_id, "messages": [{"role": "user", "content": "Hi"}],
                "stream": True, "max_tokens": tier.max_output_tokens + 1}
        response = client.post("/internal/web/model/chat/completions", json=body,
                               headers={**token, "X-Citrus-Session": "web-conversation"})
        assert response.status_code == 200 and response.content == b"data: [DONE]\n\n"
        response = client.post("/internal/web/model/chat/completions", json={**body, "model": "unsupported"}, headers=token)
        assert response.status_code == 404
        body = {"query": " citrus pests ", "providers": ["pubmed", "europepmc"], "limit": 25}
        response = client.post("/internal/web/academic/search", json=body, headers=token)
        result = response.json()
        assert (result["query"], result["providers"], result["results"]) == ("citrus pests", ["pubmed", "europepmc"], [])
        assert academic_calls == ["pubmed", "europepmc"]
        response = client.post("/internal/web/academic/search", json={**body, "providers": "unknown"}, headers=token)
        assert response.status_code == 400 and response.json()["error"]["code"] == "bad_provider"
