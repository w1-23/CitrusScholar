"""Gateway acceptance tests: accounts, quota, catalog, RAGFlow contract, DeepSeek.

RAGFlow itself is not running in unit tests, so the engine is replaced by a fake
that mirrors the official response shape. The 503-without-RAGFlow behaviour is
tested against the real engine.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

TMP = Path(tempfile.mkdtemp(prefix="citrus-v3-test-"))
os.environ["CITRUS_V3_RUNTIME"] = str(TMP)
os.environ["CITRUS_V3_DB"] = str(TMP / "app.sqlite3")
os.environ["CITRUS_V3_INVITE_REQUIRED"] = "0"
os.environ["CITRUS_V3_JWT_SECRET"] = "test-secret-value"
os.environ["CITRUS_V3_CORPUS_DIR"] = str(TMP / "corpus")
os.environ["CITRUS_V3_BOOTSTRAP_ADMIN"] = "admin"
os.environ["CITRUS_V3_RAGFLOW_MAP"] = str(TMP / "map.sqlite3")
os.environ.pop("OPENCODE_API_KEY", None)
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["BRAVE_SEARCH_API_KEY"] = ""
os.environ["TAVILY_API_KEY"] = ""
os.environ["RAGFLOW_API_KEY"] = ""
os.environ["RAGFLOW_DATASET"] = ""

from fastapi.testclient import TestClient  # noqa: E402

import app.state as state_module  # noqa: E402
from app.knowledge.engine import SearchHit  # noqa: E402
from app.main import create_app  # noqa: E402


class FakeSms:
    def __init__(self, realm):
        self.realm = realm

    def send(self, phone, out_id):
        return None

    def verify(self, phone, out_id, code):
        return code == "314159"


class FakeEngine:
    def corpus_version(self):
        return "fixture-ragflow"

    def search(self, query, *, limit=8, filters=None):
        text = "Resistant cultivars activate jasmonic acid pathways against Xanthomonas citri."
        return [
            SearchHit(
                citation_id="cite_abc123",
                source_id="doc_test",
                source_version="ragflow:testds",
                chunk_id="chk_1",
                title="Citrus canker resistance",
                authors=[],
                year=2024,
                doi="10.1000/test",
                section="",
                text=text,
                score=0.91,
                char_start=0,
                char_end=len(text),
                located=True,
            )
        ][:limit]

    def source_document(self, source_id):
        if source_id != "doc_test":
            from app.errors import ApiError

            raise ApiError("source_unknown", "未找到该文献", 404)
        return {
            "source_id": source_id,
            "source_version": "ragflow",
            "title": "Citrus canker resistance",
            "authors": [],
            "year": 2024,
            "doi": "10.1000/test",
            "license": "",
            "markdown": "Resistant cultivars activate jasmonic acid pathways against Xanthomonas citri.",
            "chunks": [{"chunk_id": "chk_1", "section": "", "char_start": 0, "char_end": 0}],
        }

    def chunk_context(self, source_id, chunk_id):
        text = "Resistant cultivars activate jasmonic acid pathways against Xanthomonas citri."
        return {
            "source_id": source_id,
            "chunk_id": chunk_id,
            "section": "",
            "char_start": 0,
            "char_end": len(text),
            "located": True,
            "text": text,
            "highlight_start": 0,
            "highlight_end": len(text),
            "context": text,
        }

    def health(self):
        return {"engine": "ragflow", "corpus_version": "test", "mapping": {"documents": 1, "parsed": 1}}


@pytest.fixture(scope="session")
def client() -> TestClient:
    state_module.get_engine = lambda _settings: FakeEngine()
    return TestClient(create_app())


def auth(client: TestClient, username: str = "researcher") -> dict:
    response = client.post(
        "/account/v1/register", json={"username": username, "password": "Citrus-Test-2026", "invite": ""}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_health_is_public(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"


def test_protected_route_requires_token(client: TestClient) -> None:
    assert client.get("/model/v1/catalog").status_code == 401
    assert client.post("/knowledge/v1/search", json={"query": "x"}).status_code == 401


def test_register_login_and_me(client: TestClient) -> None:
    headers = auth(client, "alice")
    me = client.get("/account/v1/me", headers=headers)
    assert me.status_code == 200 and me.json()["user"]["username"] == "alice"
    assert client.post("/account/v1/login", json={"username": "alice", "password": "nope-nope"}).status_code == 401


def test_duplicate_username_rejected(client: TestClient) -> None:
    auth(client, "bob")
    dup = client.post("/account/v1/register", json={"username": "bob", "password": "Citrus-Test-2026", "invite": ""})
    assert dup.status_code == 409


def test_phone_registration_and_legacy_rollback(tmp_path, monkeypatch) -> None:
    from app.config import load_settings

    monkeypatch.setenv("CITRUS_V3_RUNTIME", str(tmp_path))
    monkeypatch.setenv("CITRUS_V3_DB", str(tmp_path / "app.sqlite3"))
    monkeypatch.delenv("CITRUS_SHARED_INVITATIONS", raising=False)
    monkeypatch.setenv("CITRUS_V3_BOOTSTRAP_ADMIN", "")
    monkeypatch.setenv("CITRUS_V3_INVITE_REQUIRED", "0")
    monkeypatch.delenv("CITRUSQA_REGISTRATION_MODE", raising=False)
    credentials = {"password": "testing-credential-123"}
    legacy = TestClient(create_app(load_settings()))
    assert legacy.get("/account/v1/registration-mode").json() == {"registration_mode": "open"}
    assert legacy.post("/account/v1/register", json={"username": "legacyuser", **credentials}).status_code == 200

    monkeypatch.setenv("CITRUSQA_REGISTRATION_MODE", "PHONE")
    monkeypatch.setattr("app.services.sms_recovery.AliyunSms", FakeSms)
    bridge = "test-sms-bridge-token-abc-123456789"
    monkeypatch.setenv("CITRUS_SMS_BRIDGE_TOKEN", bridge)
    desktop = TestClient(create_app(load_settings()), client=("127.0.0.1", 50100))
    mode = desktop.get("/account/v1/registration-mode")
    assert mode.json() == {"registration_mode": "phone"}
    payload = {"username": "mobileuser", **credentials}
    missing = desktop.post("/account/v1/register", json={**payload, "invite": "CS3-EXAMPLE"})
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "phone_required"
    invalid = desktop.post("/account/v1/register", json={**payload, "phone": "+1 202 555 0100"})
    assert invalid.status_code == 400 and invalid.json()["error"]["code"] == "invalid_phone"
    phone = "+86 (138) 0013-8000"
    requested = desktop.post("/internal/account-recovery/sms/signup/send", json={"phone": phone},
                             headers={"X-Citrus-Sms-Bridge": bridge, "X-Citrus-Recovery-Client": "127.0.0.1"})
    assert requested.status_code == 200
    signed_up = desktop.post("/account/v1/register", json={**payload, "phone": phone, "code": "314159"})
    assert signed_up.status_code == 200 and "phone" not in signed_up.json()["user"]
    assert desktop.post("/account/v1/login", json={"username": "legacyuser", **credentials}).status_code == 200
    for phone in ("13800138000", "0086-13800138000", "86 13800138000"):
        duplicate = desktop.post("/account/v1/register", json={**credentials, "username": "otheruser", "phone": phone})
        assert duplicate.status_code == 400 and duplicate.json()["error"]["code"] == "invalid_sms_code"
    rows = desktop.app.state.services.db.query("SELECT phone FROM account_phones")
    assert [row["phone"] for row in rows] == ["+8613800138000"]
    second_number = "13900138000"
    requested = desktop.post("/internal/account-recovery/sms/signup/send", json={"phone": second_number},
                             headers={"X-Citrus-Sms-Bridge": bridge, "X-Citrus-Recovery-Client": "127.0.0.1"})
    assert requested.status_code == 200
    available = desktop.post("/account/v1/register", json={**credentials, "username": "otheruser", "phone": second_number, "code": "314159"})
    assert available.status_code == 200

    monkeypatch.setenv("CITRUSQA_REGISTRATION_MODE", "legacy")
    rollback = TestClient(create_app(load_settings()))
    assert rollback.get("/account/v1/registration-mode").json() == {"registration_mode": "open"}
    assert rollback.post("/account/v1/login", json=payload).status_code == 200
    assert rollback.post("/account/v1/login", json={"username": "legacyuser", **credentials}).status_code == 200


def test_catalog_reports_upstream_state(client: TestClient) -> None:
    headers = auth(client, "carol")
    body = client.get("/model/v1/catalog", headers=headers).json()
    assert body["models"]
    assert body["upstream"]["mode"] == "opencode"
    assert body["upstream"]["session_header"] == "x-opencode-session"
    assert body["upstream"]["configured"] is False  # no OPENCODE_API_KEY in tests


def test_upstream_headers_carry_opencode_session() -> None:
    from app.config import load_settings
    from app.services.upstream import UpstreamGateway

    settings = load_settings()
    from dataclasses import replace

    gateway = UpstreamGateway(replace(settings, upstream_key="test-key", upstream_base="https://example.test/v1"))
    headers = gateway.headers(session="conv-42")
    assert headers["x-opencode-session"] == "conv-42"
    assert headers["User-Agent"].startswith("CitrusScholar")
    assert headers["Authorization"] == "Bearer test-key"


def test_chat_without_upstream_key_is_503(client: TestClient) -> None:
    headers = auth(client, "dave")
    response = client.post("/model/v1/chat/completions", headers=headers, json={"messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 503


def test_knowledge_search_citation_roundtrip(client: TestClient) -> None:
    headers = auth(client, "dana")
    body = client.post("/knowledge/v1/search", json={"query": "canker", "limit": 3}, headers=headers).json()
    hit = body["results"][0]
    for field in ("citation_id", "source_id", "chunk_id", "text", "char_start", "char_end", "located"):
        assert field in hit
    chunk = client.get(f"/knowledge/v1/sources/{hit['source_id']}/chunks/{hit['chunk_id']}", headers=headers).json()
    assert chunk["located"] is True
    assert chunk["context"][chunk["highlight_start"]:chunk["highlight_end"]].strip()


def test_unknown_source_is_404(client: TestClient) -> None:
    headers = auth(client, "erin")
    assert client.get("/knowledge/v1/sources/doc_missing", headers=headers).status_code == 404


def test_web_capability_and_routes_require_auth(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(client.app.state.services.web._providers._free, "available", False)
    assert client.get("/web/v1/capabilities").status_code == 401
    assert client.post("/web/v1/search", json={"query": "citrus"}).status_code == 401
    assert client.post("/web/v1/browse", json={"url": "https://example.org/"}).status_code == 401
    headers = auth(client, "web-capabilities")
    assert client.get("/web/v1/capabilities", headers=headers).json() == {
        "search": {"available": False}, "browse": {"available": True},
    }
    response = client.post("/web/v1/search", json={"query": "citrus"}, headers=headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "search_unconfigured"
    for invalid in ({"language": "not a language"}, {"days": 366}, {"days": 0}, {"days": True}):
        response = client.post("/web/v1/search", json={"query": "citrus", **invalid}, headers=headers)
        assert response.status_code == 422


def test_web_audit_does_not_store_query_or_url(client: TestClient, monkeypatch) -> None:
    from app.services.searchproviders import SearchResult

    headers = auth(client, "web-audit")
    web = client.app.state.services.web
    query = "private citrus query"
    url = "https://example.org/?private=example"

    async def mock_search(provider, value, limit, *, language, days):
        assert (provider, value, limit, language, days) == ("exa", query, 8, None, None)
        return SearchResult(value, [], provider)

    async def mock_browse(*, url, max_chars, scope, offset, browse_cursor):
        assert (url, max_chars, offset, browse_cursor) == ("https://example.org/?private=example", 8000, 0, None)
        assert scope.startswith("desktop:")
        return {"url": url, "title": "Example", "markdown": "Text", "truncated": False, "content_type": "text/plain"}

    monkeypatch.setattr(web._providers, "configured", lambda: ("exa",))
    monkeypatch.setattr(web._providers, "search", mock_search)
    monkeypatch.setattr(web, "browse", mock_browse)
    response = client.post("/web/v1/search", json={"query": query}, headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert (payload["query"], payload["results"], payload["provider"], payload["page_size"]) == (query, [], "exa", 12)
    assert client.post("/web/v1/browse", json={"url": url}, headers=headers).status_code == 200
    records = client.app.state.services.audit.recent(2)
    assert [record["action"] for record in records] == ["web.browse", "web.search"]
    assert all(not record["target"] and query not in record["detail"] and url not in record["detail"] for record in records)


def test_deepseek_search_without_key_is_503(client: TestClient) -> None:
    headers = auth(client, "grace")
    response = client.post("/web/v1/deepseek/search", json={"query": "citrus"}, headers=headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "deepseek_unconfigured"


def test_fetch_rejects_non_http(client: TestClient) -> None:
    headers = auth(client, "frank")
    assert client.post("/web/v1/deepseek/fetch", json={"url": "file:///etc/passwd"}, headers=headers).status_code == 400


def test_admin_invite_requires_admin(client: TestClient) -> None:
    headers = auth(client, "heidi")
    assert client.post("/account/v1/invites", json={"note": "x"}, headers=headers).status_code == 403


def test_knowledge_without_ragflow_is_503() -> None:
    """The real engine must refuse instead of falling back to another index."""
    from app.config import load_settings
    from app.knowledge.engine import RagflowEngine
    from app.errors import ApiError

    settings = load_settings()
    engine = RagflowEngine(settings)
    with pytest.raises(ApiError) as excinfo:
        engine.search("citrus canker")
    assert excinfo.value.status_code == 503
    health = engine.health()
    assert health["engine"] == "ragflow"


def test_sms_recovery_revokes_existing_desktop_sessions(tmp_path, monkeypatch) -> None:
    from app.config import load_settings
    from app.services.sms_recovery import SmsSignup

    monkeypatch.setenv("CITRUS_V3_RUNTIME", str(tmp_path))
    monkeypatch.setenv("CITRUS_V3_DB", str(tmp_path / "app.sqlite3"))
    monkeypatch.setenv("CITRUSQA_REGISTRATION_MODE", "phone")
    bridge = "test-sms-bridge-token-abc-123456789"
    monkeypatch.setenv("CITRUS_SMS_BRIDGE_TOKEN", bridge)
    monkeypatch.setattr("app.services.sms_recovery.AliyunSms", FakeSms)
    app = create_app(load_settings())
    client = TestClient(app, client=("127.0.0.1", 50100))
    phone = "+8613800000001"
    state = app.state.services
    signup = SmsSignup("desktop", state.db.session, state.settings.jwt_secret)
    signup.prepare_send(phone, FakeSms("desktop"), lambda conn, mobile: False)()
    account = {"username": "smsrecover", "password": "original-password-1", "phone": phone, "code": "314159"}
    registered = client.post("/account/v1/register", json=account)
    assert registered.status_code == 200
    auth_header = {"Authorization": "Bearer " + registered.json()["token"]}
    assert client.get("/account/v1/me", headers=auth_header).status_code == 200
    root = "/internal/account-recovery/sms"
    assert client.post(root + "/send", json={"phone": phone}).status_code == 403
    headers = {"X-Citrus-Sms-Bridge": bridge, "X-Citrus-Recovery-Client": "127.0.0.1"}
    assert client.post(root + "/send", json={"phone": phone}, headers=headers).status_code == 200
    replacement = {"phone": phone, "replacement": "replacement-password-2", "code": "314159"}
    assert client.post(root + "/reset", json=replacement, headers=headers).status_code == 200
    assert client.post(root + "/reset", json=replacement, headers=headers).status_code == 400
    assert client.get("/account/v1/me", headers=auth_header).status_code == 401
    assert client.post("/account/v1/login", json={"username": "smsrecover", "password": replacement["replacement"]}).status_code == 200
