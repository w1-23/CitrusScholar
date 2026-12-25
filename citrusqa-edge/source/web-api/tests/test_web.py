"""Unit and API tests for the web product.

Run with: cd api && PYTHONPATH=. ../.venv/bin/python -m pytest -q
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database, now
from app.main import create_app
from app.retrieval.knowledge import SearchResult, SourceContext
from app.services.retention import purge_expired


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    base = Settings.load()
    return replace(
        base,
        runtime_dir=tmp_path,
        db_path=tmp_path / "web.sqlite3",
        frontend_dir=tmp_path / "dist",
        jwt_secret="test-secret",
        internal_token="test-internal-token",
        registration_mode="open",
        invite_code="",
        daily_question_limit=10,
        academic_enabled=False,
        upstream_key="",
    )


@pytest.fixture()
def client(settings: Settings) -> TestClient:
    app = create_app(settings)
    with TestClient(app, client=("127.0.0.1", 50000)) as test_client:
        yield test_client


def make_invite(client: TestClient, *, max_uses: int = 100, note: str = "test") -> str:
    state = client.app.state.services
    return state.invites.create("test", note=note, max_uses=max_uses).code


def register(client: TestClient, email: str, password: str = "Passw0rd!test", *, max_uses: int = 100) -> dict:
    code = make_invite(client, max_uses=max_uses)
    response = client.post(
        "/api/auth/register", json={"email": email, "password": password, "invite": code}
    )
    assert response.status_code == 200, response.text
    return response.json()


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------------- auth
def test_register_login_and_profile(client: TestClient) -> None:
    out = register(client, "a@example.com")
    assert out["user"]["email"] == "a@example.com"
    assert out["quota"]["limit"] == 10
    assert out["quota"]["remaining"] == 10

    me = client.get("/api/auth/me", headers=auth(out["token"]))
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "a@example.com"

    login = client.post("/api/auth/login", json={"email": "a@example.com", "password": "Passw0rd!test"})
    assert login.status_code == 200

    bad = client.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-password"})
    assert bad.status_code == 401


def test_duplicate_email_rejected(client: TestClient) -> None:
    register(client, "dup@example.com")
    second = client.post(
        "/api/auth/register",
        json={"email": "dup@example.com", "password": "Passw0rd!test", "invite": make_invite(client)},
    )
    assert second.status_code == 409


def test_password_change_revokes_old_token(client: TestClient) -> None:
    out = register(client, "revoke@example.com")
    changed = client.post(
        "/api/auth/password",
        headers=auth(out["token"]),
        json={"current": "Passw0rd!test", "new": "NewPassw0rd!"},
    )
    assert changed.status_code == 200
    old = client.get("/api/auth/me", headers=auth(out["token"]))
    assert old.status_code == 401
    fresh = changed.json()["token"]
    assert client.get("/api/auth/me", headers=auth(fresh)).status_code == 200


# -------------------------------------------------------------------- quota
def test_daily_quota_counts_questions(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    out = register(client, "quota@example.com")
    app = client.app
    state = app.state.services
    user = state.users.by_email("quota@example.com")
    assert user is not None
    conv = state.conversations.create(user, title="t")
    for index in range(10):
        state.conversations.accept_official(user, conv, f"q{index}", f"official_{index}")

    summary = state.quota.summary(user)
    assert (summary["limit"], summary["used"], summary["remaining"]) == (10, 10, 0)
    assert summary["resets_at"].endswith("T00:00:00+08:00")

    async def resolve_model(_request, _tier):
        return {"model_id": "standard"}

    monkeypatch.setattr("app.routers.chat.resolve_official_model", resolve_model)
    blocked = client.post("/api/chat/ask", headers=auth(out["token"]), json={"text": "还能问吗"})
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "quota_exceeded"


def test_quota_resets_next_day(client: TestClient) -> None:
    out = register(client, "reset@example.com")
    state = client.app.state.services
    user = state.users.by_email("reset@example.com")
    assert user is not None
    conversation = state.conversations.create(user, title="old")
    message = state.conversations.add_message(conversation, role="user", content="yesterday")
    with state.db.connect() as connection:
        connection.execute(
            "UPDATE messages SET created_at = ? WHERE id = ?", (int(time.time()) - 40 * 3600, message.id)
        )
    assert state.quota.summary(user)["used"] == 0
    me = client.get("/api/auth/me", headers=auth(out["token"]))
    assert me.json()["quota"]["remaining"] == 10


# --------------------------------------------------------------- ownership
def test_conversations_are_per_user(client: TestClient) -> None:
    alice = register(client, "alice@example.com")
    bob = register(client, "bob@example.com")
    state = client.app.state.services
    user = state.users.by_email("alice@example.com")
    assert user is not None
    conversation = state.conversations.create(user, title="alice only")

    denied = client.get(f"/api/chat/conversations/{conversation.id}", headers=auth(bob["token"]))
    assert denied.status_code == 404

    allowed = client.get(f"/api/chat/conversations/{conversation.id}", headers=auth(alice["token"]))
    assert allowed.status_code == 200

    listed = client.get("/api/chat/conversations", headers=auth(bob["token"]))
    assert listed.json()["conversations"] == []


# ---------------------------------------------------------------- internal
def test_internal_endpoints_require_token(client: TestClient) -> None:
    anonymous = client.post("/internal/knowledge/search", json={"query": "x"})
    assert anonymous.status_code == 401
    wrong = client.post(
        "/internal/knowledge/search", json={"query": "x"}, headers={"X-Web-Internal-Token": "nope"}
    )
    assert wrong.status_code == 401


def test_model_proxy_accepts_bearer_internal_token(client: TestClient) -> None:
    # Without a configured provider the proxy must answer 503, never call out.
    response = client.post(
        "/internal/model/v1/chat/completions",
        json={"model": "fast", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": "Bearer test-internal-token"},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "model_unconfigured"


def test_public_web_tool_relay(settings, monkeypatch):
    settings = replace(settings, public_web_token="desktop-bridge-fixture", public_web_port=8801)
    app = create_app(settings)
    original_client = httpx.AsyncClient

    def gateway(request):
        assert request.url.host == "127.0.0.1" and request.url.port == 8801
        assert request.headers["X-Citrus-Public-Web-Token"] == settings.public_web_token
        assert "X-Web-Internal-Token" not in request.headers
        if request.url.path == "/internal/web/search":
            assert json.loads(request.content) == {"query": "citrus", "limit": 2}
            return httpx.Response(200, json={"results": [], "provider": "deepseek"})
        assert request.url.path == "/internal/web/browse"
        assert json.loads(request.content) == {"url": "https://example.com"}
        return httpx.Response(422, json={"error": {"code": "browse_no_text"}})

    def gateway_client(**kwargs):
        assert kwargs["trust_env"] is False
        return original_client(transport=httpx.MockTransport(gateway), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", gateway_client)
    headers = {"X-Web-Internal-Token": settings.internal_token}
    path = "/internal/web/search"
    body = {"query": "citrus", "limit": 2}
    with TestClient(app, client=("127.0.0.1", 1234)) as local:
        assert local.post(path, json=body).status_code == 401
        assert local.post(path, json=body, headers={**headers, "X-Real-IP": "127.0.0.1"}).status_code == 403
        result = local.post(path, json=body, headers=headers)
        assert result.status_code == 200 and result.json()["provider"] == "deepseek"
        failed = local.post("/internal/web/browse", json={"url": "https://example.com"}, headers=headers)
        assert failed.status_code == 422 and failed.json()["error"]["code"] == "browse_no_text"
    with TestClient(app, client=("198.51.100.40", 1234)) as remote:
        assert remote.post(path, json=body, headers=headers).status_code == 403


def test_gateway_pagination_scope_is_owned_and_server_derived(settings, monkeypatch):
    settings = replace(settings, public_web_token="test-gateway", public_web_port=8801, academic_enabled=True)
    app = create_app(settings)
    original_client = httpx.AsyncClient
    scopes = []

    def gateway(request):
        scopes.append(request.headers["X-Citrus-Search-Scope"])
        return httpx.Response(200, json={"query": "citrus", "results": [], "next_cursor": "continuation"})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(gateway), **kwargs))
    with TestClient(app, client=("127.0.0.1", 1234)) as local:
        owner = register(local, "scope-owner@example.com")["user"]["id"]
        visitor = register(local, "scope-visitor@example.com")["user"]["id"]
        state = app.state.services
        conversation = state.conversations.create(state.users.by_id(owner), title="Citrus")
        base_headers = {"X-Web-Internal-Token": settings.internal_token}
        headers = {**base_headers, "X-Citrus-User-Id": owner, "X-Citrus-Conversation-Id": conversation.id,
                   "X-Citrus-Search-Scope": "supplied-by-caller"}
        for path, body in [("/internal/web/search", {"cursor": "continuation"}),
                           ("/internal/academic/search", {"cursor": "continuation"}),
                           ("/internal/web/browse", {"url": "https://example.com", "offset": 1000,
                                                     "browse_cursor": "continuation"})]:
            assert local.post(path, json=body, headers=base_headers).status_code == 403
            assert local.post(path, json=body, headers={**headers, "X-Citrus-User-Id": visitor}).status_code == 404
            assert local.post(path, json=body, headers=headers).status_code == 200
    assert len(scopes) == 3 and len(set(scopes)) == 1 and scopes[0] != "supplied-by-caller"


def test_clarification_is_forwarded_only_for_conversation_owner(client, monkeypatch):
    owner = register(client, "clarification-owner@example.com")
    visitor = register(client, "clarification-visitor@example.com")
    state = client.app.state.services
    conversation = state.conversations.create(state.users.by_id(owner["user"]["id"]), title="Citrus")
    prompt_id = "4b46e32f-aa99-4be3-84ab-1f25fe19386e"
    body = {"conversation_id": conversation.id, "id": prompt_id, "answer": " 新梢 "}
    received = []
    original_client = httpx.AsyncClient

    def runtime(request):
        assert request.url.path == f"/v1/sessions/{conversation.id}/clarify"
        received.append(json.loads(request.content))
        return httpx.Response(200 if len(received) == 1 else 409)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(runtime), **kwargs))
    assert client.post("/api/chat/clarify", headers=auth(visitor["token"]), json=body).status_code == 404
    assert client.post("/api/chat/clarify", headers=auth(owner["token"]), json=body).status_code == 200
    expired = client.post("/api/chat/clarify", headers=auth(owner["token"]), json=body)
    assert expired.status_code == 409 and expired.json()["error"]["code"] == "clarification_closed"
    assert received == [{"user_id": owner["user"]["id"], "id": prompt_id, "answer": "新梢"}] * 2


def test_official_web_preference_and_citations(client, monkeypatch):
    user_headers = auth(register(client, "web-preference@example.com")["token"])
    original_client = httpx.AsyncClient
    sent = []
    citation = {"n": 1, "kind": "web", "title": "Citrus", "url": "https://example.com"}
    snapshot = {
        "blocks": [
            {"kind": "process", "id": "step-1", "items": [], "reasoning": "Checking sources"},
            {"kind": "answer", "id": "answer-1", "text": "Citrus [1]"},
        ],
        "sources": [{"ref": "W000000000001", "title": "Citrus", "url": "https://example.com", "n": 1}],
    }

    async def resolve_model(_request, tier):
        return {"model_id": tier or "standard", "capabilities": ["vision"], "thinking_levels": ["off", "high"]}

    monkeypatch.setattr("app.routers.chat.resolve_official_model", resolve_model)

    def runtime(request):
        sent.append(json.loads(request.content))
        diagnostics = {"model_tier": "standard", "thinking_level": "high",
                       "available_tools": ["academic_search", "unknown"], "private": "ignored"}
        tool = {"phase": "end", "name": "academic_search", "ok": False}
        data = f'event: diagnostics\ndata: {json.dumps(diagnostics)}\n\n'
        data += f'event: tool\ndata: {json.dumps(tool)}\n\n'
        data += f'event: citations\ndata: {json.dumps({"citations": [citation]})}\n\n'
        read = {**citation, "text": "Verified passage", "read_state": "read"}
        data += f'event: citations\ndata: {json.dumps({"citations": [read]})}\n\n'
        data += f'event: process\ndata: {json.dumps(snapshot)}\n\n'
        data += 'event: delta\ndata: {"text":"Citrus [1]"}\n\nevent: done\ndata: {}\n\n'
        return httpx.Response(200, text=data)

    def runtime_client(**kwargs):
        return original_client(transport=httpx.MockTransport(runtime), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", runtime_client)
    for enabled in (None, False):
        body = {"text": "question", "submission_id": f"submission_{enabled}"}
        if enabled is not None:
            body["web_enabled"] = enabled
        answer = client.post("/api/chat/ask", headers=user_headers, json=body)
        assert answer.status_code == 200 and '"kind": "web"' in answer.text
        assert sent[-1]["web_enabled"] is (True if enabled is None else enabled)
        assert sent[-1]["model_tier"] == "standard"
        assert "academic_search" not in sent[-1]["research_tools"]
        assert "event: process" in answer.text
        assert "event: diagnostics" not in answer.text
    conversation_id = sent[-1]["conversation_id"]
    detail = client.get(f"/api/chat/conversations/{conversation_id}", headers=user_headers)
    assert detail.json()["messages"][-1]["citations"] == [
        {**citation, "text": "Verified passage", "read_state": "read"},
    ]
    with client.app.state.services.db.connect() as connection:
        row = connection.execute("SELECT detail FROM audit_log WHERE action=? AND target=?",
                                 ("chat.answer", conversation_id)).fetchone()
    assert json.loads(row["detail"])["research"] == {
        "model_tier": "standard", "thinking_level": "high", "available_tools": ["academic_search"],
        "calls": {"academic_search": {"completed": 0, "failed": 1}},
    }
    assert detail.json()["messages"][-1]["process"] == snapshot
    resume = {"resume": True, "submission_id": "submission_False"}
    assert client.post("/api/chat/ask", headers=user_headers, json={**resume, "web_enabled": True}).status_code == 400
    answer = client.post("/api/chat/ask", headers=user_headers, json=resume)
    assert answer.status_code == 200 and sent[-1]["resume"] is True
    assert "web_enabled" not in sent[-1]
    assert "model_tier" not in sent[-1]
    invalid = client.post("/api/chat/ask", headers=user_headers, json={"text": "question", "web_enabled": "false"})
    assert invalid.status_code == 422


def test_account_response_preferences_snapshot(client, monkeypatch):
    owner = auth(register(client, "response-preferences@example.com")["token"])
    visitor = auth(register(client, "preferences-other@example.com")["token"])
    endpoint = "/api/auth/response-preferences"
    assert client.get(endpoint).status_code == 401
    assert client.get(endpoint, headers=owner).json() == {"preferences": None}

    sent = []

    async def resolve_model(_request, tier):
        levels = ["high"] if tier == "standard-only" else ["off", "low", "high"]
        return {"model_id": tier or "standard", "capabilities": ["vision"], "thinking_levels": levels}

    async def runtime_ask(conversation_id, **payload):
        sent.append({"conversation_id": conversation_id, **payload})
        yield "delta", {"text": "Fixture answer"}
        yield "done", {}

    monkeypatch.setattr("app.routers.chat.resolve_official_model", resolve_model)
    monkeypatch.setattr(client.app.state.services.runtime, "ask", runtime_ask)
    body = {"text": "Question", "submission_id": "prefs-first", "use_response_preferences": True}
    blocked = client.post("/api/chat/ask", headers=owner, json=body)
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "response_preferences_required"
    assert not sent
    assert client.post("/api/chat/ask", headers=visitor, json={"text": "Legacy"}).status_code == 200
    assert sent[-1]["text"] == "Legacy"

    fields = {
        "detail": {"preset": "detailed"}, "freshness": {"preset": "latest"},
        "literature": {"preset": "reviews"}, "language": {"preset": "zh-CN"},
        "thinking": {"custom": "推理档位用低档。"},
    }
    structured = {"mode": "structured", "fields": fields}
    saved = client.put(endpoint, headers=owner, json=structured)
    assert saved.json() == {"preferences": structured}
    assert saved.headers["Cache-Control"] == "no-store"
    assert client.get(endpoint, headers=visitor).json() == {"preferences": None}
    assert client.post("/api/chat/ask", headers=owner, json=body).status_code == 200
    first = sent[-1]
    assert first["thinking_level"] == "low"
    assert first["text"].startswith("Question\n\n【我的回答偏好")
    assert "优先引用可靠的综述" in first["text"] and "用简体中文回答" in first["text"]

    manual = {"mode": "manual", "text": "Use bullet points.\nthinking level: high"}
    assert client.put(endpoint, headers=owner, json=manual).json() == {"preferences": manual}
    assert client.put(endpoint, headers=owner, json={**manual, "fields": fields}).status_code == 422
    assert client.get(endpoint, headers=owner).json() == {"preferences": manual}

    resume = client.post("/api/chat/ask", headers=owner, json={"resume": True, "submission_id": body["submission_id"]})
    assert resume.status_code == 200
    assert sent[-1]["resume"] and sent[-1]["text"] == "" and sent[-1]["thinking_level"] is None
    second = {**body, "submission_id": "prefs-second", "conversation_id": first["conversation_id"], "text": "Next question"}
    assert client.post("/api/chat/ask", headers=owner, json=second).status_code == 200
    assert sent[-1]["thinking_level"] == "high"
    assert "Use bullet points." in sent[-1]["text"] and "优先引用可靠的综述" not in sent[-1]["text"]
    detail = client.get(f"/api/chat/conversations/{first['conversation_id']}", headers=owner)
    assert [row["content"] for row in detail.json()["messages"] if row["role"] == "user"] == ["Question", "Next question"]

    override = {**second, "submission_id": "prefs-override", "thinking_level": "low"}
    assert client.post("/api/chat/ask", headers=owner, json=override).status_code == 200
    assert sent[-1]["thinking_level"] == "low"
    assert client.put(endpoint, headers=owner, json={**manual, "text": "推理强度：低档"}).status_code == 200
    unsupported = {**second, "submission_id": "prefs-unsupported", "model_tier": "standard-only"}
    assert client.post("/api/chat/ask", headers=owner, json=unsupported).status_code == 200
    assert sent[-1]["thinking_level"] is None


@pytest.mark.parametrize(("text", "expected"), [
    ("推理档位用低档。", "low"), ("推理强度：极高！", "xhigh"), ("Thinking level: HIGH", "high"),
    ("推理档位用低档\n推理档位用低档。", "low"), ("推理档位用低档\n推理档位用高档", None),
    ("有时推理档位用低档", None), ("优先提供简洁回答", None), ("high", None),
])
def test_explicit_response_preference_reasoning(text, expected):
    from app.services.response_preferences import requested_level

    assert requested_level({"mode": "manual", "text": text}) == expected


# ------------------------------------------------------------------ upload
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def test_image_validation_and_one_shot_use(client: TestClient) -> None:
    out = register(client, "image@example.com")
    good = client.post("/api/media", headers=auth(out["token"]), files={"file": ("a.png", PNG, "image/png")})
    assert good.status_code == 200
    image_id = good.json()["image_id"]

    # Restricted to the owner.
    other = register(client, "other@example.com")
    state = client.app.state.services
    user = state.users.by_email("other@example.com")
    assert user is not None
    from app.errors import ApiError

    with pytest.raises(ApiError, match="图片已过期"), state.db.connect() as connection:
        state.uploads.take(connection, user.id, image_id)

    bad = client.post(
        "/api/media", headers=auth(out["token"]), files={"file": ("a.txt", b"hello", "text/plain")}
    )
    assert bad.status_code == 415

    owner = state.users.by_email("image@example.com")
    assert owner is not None
    with state.db.connect() as connection:
        data, mime = state.uploads.take(connection, owner.id, image_id)
    assert data == PNG and mime == "image/png"
    with pytest.raises(ApiError, match="图片已过期"), state.db.connect() as connection:
        state.uploads.take(connection, owner.id, image_id)


# --------------------------------------------------------------- retention
def test_retention_purges_rows_files_and_pi_sessions(client: TestClient, settings: Settings) -> None:
    out = register(client, "retain@example.com")
    state = client.app.state.services
    user = state.users.by_email("retain@example.com")
    assert user is not None
    conversation = state.conversations.create(user, title="old")
    state.conversations.add_message(conversation, role="user", content="hi")

    session_dir = settings.runtime_dir / "sessions" / conversation.id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "session.jsonl").write_text("{}", encoding="utf-8")

    with state.db.connect() as connection:
        connection.execute("UPDATE conversations SET purge_after = ? WHERE id = ?", (now() - 10, conversation.id))

    result = purge_expired(state.db, settings, state.uploads)
    assert result["conversations"] == 1
    assert not session_dir.exists()
    assert state.db.fetch_one("SELECT 1 FROM conversations WHERE id = ?", (conversation.id,)) is None
    assert state.db.fetch_one("SELECT 1 FROM messages WHERE conversation_id = ?", (conversation.id,)) is None
    assert client.get("/api/chat/conversations", headers=auth(out["token"])).json()["conversations"] == []


def test_knowledge_requires_active_web_account_and_preserves_original_text(client, monkeypatch) -> None:
    user_id = register(client, "knowledge@example.com")["user"]["id"]
    runtime_header = {"X-Web-Internal-Token": "test-internal-token"}
    headers = {**runtime_header, "X-Citrus-User-Id": user_id}
    path = "/internal/knowledge/search"
    original = "# A Real Title\n\nOriginal passage with  spacing."
    calls = []

    async def search(_self, account, query, limit):
        calls.append((account, query, limit))
        return SearchResult.model_validate({"request_id": "kq_test", "corpus_version": "test", "results": [{
            "citation_id": "cite_test", "source_id": "doc_test", "source_version": "ragflow", "chunk_id": "chunk_test",
            "title": "A Real Title", "authors": [], "year": None, "doi": "", "section": "", "text": original,
            "score": 0.6, "char_start": 0, "char_end": len(original), "located": True, "source_type": "core",
        }]})

    async def read(_self, account, source_id, chunk_id):
        calls.append((account, source_id, chunk_id))
        return SourceContext(source_id=source_id, source_type="core", chunk_id=chunk_id, section="", char_start=0,
                             char_end=len(original), located=True, text=original, context=original,
                             highlight_start=0, highlight_end=len(original))

    client_type = type(client.app.state.services.retrieval)
    monkeypatch.setattr(client_type, "search", search)
    monkeypatch.setattr(client_type, "source", read)
    assert client.post(path, headers=runtime_header, json={"query": "leaf"}).status_code == 401
    assert client.post(path, headers={**headers, "X-Real-IP": "127.0.0.1"}, json={"query": "leaf"}).status_code == 403
    assert client.post(path, headers=headers, json={"query": "leaf", "limit": 13}).status_code == 422
    result = client.post(path, headers=headers, json={"query": " leaf "})
    assert result.status_code == 200 and result.json()["results"][0]["text"] == original
    assert result.json()["results"][0]["source_type"] == "core"
    source_path = "/internal/knowledge/sources/doc_test/chunks/chunk_test"
    context = client.get(source_path, headers=headers)
    assert context.status_code == 200 and context.json()["context"] == original
    with client.app.state.services.db.connect() as connection:
        connection.execute("UPDATE users SET status = 'disabled' WHERE id = ?", (user_id,))
    assert client.get(source_path, headers=headers).status_code == 401
    assert calls == [(user_id, "leaf", 12), (user_id, "doc_test", "chunk_test")]


def test_delete_conversation_removes_files(client: TestClient, settings: Settings) -> None:
    out = register(client, "delete@example.com")
    state = client.app.state.services
    user = state.users.by_email("delete@example.com")
    assert user is not None
    conversation = state.conversations.create(user, title="bye")
    session_dir = settings.runtime_dir / "sessions" / conversation.id
    session_dir.mkdir(parents=True)
    response = client.delete(f"/api/chat/conversations/{conversation.id}", headers=auth(out["token"]))
    assert response.status_code == 200
    assert not session_dir.exists()


def test_public_config_hides_provider_details(client: TestClient) -> None:
    config = client.get("/api/site/config").json()
    assert "model" not in config
    assert config["daily_question_limit"] == 10
    assert config["retention_days"] == 7


def test_archive_lifecycle_and_feedback(client: TestClient) -> None:
    owner = register(client, "archive-owner@example.com")
    outsider = register(client, "archive-other@example.com")
    headers = auth(owner["token"])
    other_headers = auth(outsider["token"])
    state = client.app.state.services
    user = state.users.by_id(owner["user"]["id"])
    other = state.users.by_id(outsider["user"]["id"])
    one = state.conversations.create(user, "one")
    two = state.conversations.create(user, "two")
    foreign = state.conversations.create(other, "foreign")
    question = state.conversations.add_message(one, role="user", content="original question")
    answer = state.conversations.add_message(one, role="assistant", content="original answer")
    root = "/api/chat/conversations"
    url = f"{root}/{one.id}"
    vote_url = f"{url}/messages/{answer.id}/feedback"

    assert client.patch(url, headers=other_headers, json={"title": "blocked"}).status_code == 404
    renamed = client.patch(url, headers=headers, json={"title": "  renamed  "})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["conversation"]["title"] == "renamed"
    assert client.patch(url, headers=headers, json={"title": "   "}).status_code == 400
    rejected = client.post(f"{root}/archive", headers=headers,
                           json={"name": "blocked", "conversation_ids": [one.id, foreign.id]})
    assert rejected.status_code == 404
    assert not state.db.fetch_all("SELECT * FROM conversation_archive_groups")
    from app.services.turn_hub import TurnJob
    state.turns._jobs[(user.id, "active")] = TurnJob("active", user.id, one.id)
    try:
        assert client.post(f"{root}/archive", headers=headers,
                           json={"name": "busy", "conversation_ids": [one.id]}).status_code == 409
        assert client.delete(url, headers=headers).status_code == 409
    finally:
        del state.turns._jobs[(user.id, "active")]
    archived = client.post(f"{root}/archive", headers=headers,
                           json={"name": " bibliography ", "conversation_ids": [one.id, two.id]})
    assert archived.status_code == 200, archived.text
    group = archived.json()["group"]
    assert group["name"] == "bibliography" and group["conversation_ids"] == [one.id, two.id]
    listed = client.get(root, headers=headers).json()["conversations"]
    assert {row["archive_group_id"] for row in listed} == {group["id"]}
    assert {row["archive_group_name"] for row in listed} == {"bibliography"}
    assert client.put(vote_url, headers=other_headers, json={"vote": "up"}).status_code == 404
    assert client.put(f"{url}/messages/{question.id}/feedback", headers=headers, json={"vote": "up"}).status_code == 404
    assert client.put(vote_url, headers=headers, json={"vote": "invalid"}).status_code == 422
    for vote in ("up", "up", "down", None, None):
        assert client.put(vote_url, headers=headers, json={"vote": vote}).json() == {"feedback": vote, "feedback_categories": [], "feedback_detail": ""}
        row = client.get(url, headers=headers).json()
        assert [item["id"] for item in row["messages"]] == [question.id, answer.id]
        assert row["messages"][1]["feedback"] == vote
    assert client.put(vote_url, headers=headers, json={"vote": "up"}).status_code == 200
    stored = state.db.fetch_one("SELECT user_id, message_id, conversation_id, vote, updated_at FROM assistant_message_feedback")
    assert tuple(stored)[:4] == (user.id, answer.id, one.id, "up") and stored["updated_at"] > 0
    assert client.post(f"{root}/restore", headers=headers, json={"conversation_ids": [one.id]}).status_code == 200
    assert client.get(url, headers=headers).json()["conversation"]["archive_group_id"] is None
    assert client.get(f"{root}/{two.id}", headers=headers).json()["conversation"]["purge_after"] == two.purge_after
    assert client.delete(f"{root}/{two.id}", headers=headers).status_code == 200
    assert not state.db.fetch_all("SELECT * FROM conversation_archive_groups")
    assert client.delete(url, headers=headers).status_code == 200
    assert not state.db.fetch_all("SELECT * FROM assistant_message_feedback")


def test_move_archives_and_record_detailed_feedback(client: TestClient) -> None:
    owner = register(client, "folders-owner@example.com")
    other = register(client, "folders-other@example.com")
    state = client.app.state.services
    owner_user = state.users.by_id(owner["user"]["id"])
    other_user = state.users.by_id(other["user"]["id"])
    first = state.conversations.create(owner_user, "first")
    second = state.conversations.create(owner_user, "second")
    third = state.conversations.create(owner_user, "third")
    foreign = state.conversations.create(other_user, "foreign")
    answer = state.conversations.add_message(first, role="assistant", content="answer")
    headers = auth(owner["token"])
    root = "/api/chat/conversations"

    def archive(**body):
        return client.post(f"{root}/archive", headers=headers, json=body)

    old = archive(name="old", conversation_ids=[first.id]).json()["group"]
    dest = archive(name="target", conversation_ids=[second.id]).json()["group"]
    foreign_group = state.conversations.archive(other_user, "private", [foreign.id])
    assert archive(group_id=foreign_group["id"], conversation_ids=[first.id]).status_code == 404
    assert archive(group_id=dest["id"], conversation_ids=[first.id, foreign.id]).status_code == 404
    assert client.get(f"{root}/{first.id}", headers=headers).json()["conversation"]["archive_group_id"] == old["id"]
    assert archive(name="both", group_id=dest["id"], conversation_ids=[first.id]).status_code == 400
    for _ in range(2):
        group = archive(group_id=dest["id"], conversation_ids=[first.id, third.id]).json()["group"]
        assert group == {"id": dest["id"], "name": "target", "conversation_ids": [first.id, third.id]}
    assert archive(name="target", conversation_ids=[first.id, third.id]).json()["group"]["id"] == dest["id"]
    assert not state.db.fetch_one("SELECT id FROM conversation_archive_groups WHERE id = ?", (old["id"],))
    vote_url = f"{root}/{first.id}/messages/{answer.id}/feedback"
    vote = {"vote": "down", "categories": ["pdf_incomplete", "other", "other"], "detail": "  missing page  "}
    expected = {"feedback": "down", "feedback_categories": ["pdf_incomplete", "other"], "feedback_detail": "missing page"}
    assert client.put(vote_url, headers=auth(other["token"]), json=vote).status_code == 404
    for _ in range(2):
        assert client.put(vote_url, headers=headers, json=vote).json() == expected
    assert client.put(vote_url, headers=headers, json={"vote": "up", "categories": ["slow"]}).status_code == 400
    stored = client.get(f"{root}/{first.id}", headers=headers).json()["messages"][0]
    assert {key: stored[key] for key in expected} == expected
    assert client.put(vote_url, headers=headers, json={"vote": None}).json() == {
        "feedback": None, "feedback_categories": [], "feedback_detail": "",
    }


def test_stream_done_identifies_persisted_answer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    out = register(client, "feedback-stream@example.com")

    async def resolve_model(_request, _tier):
        return {"model_id": "standard"}

    async def ask(_self, _conversation_id, **_kwargs):
        yield "delta", {"text": "draft ", "draft": True}
        yield "delta", {"text": "answer", "draft": True}
        yield "answer_final", {"text": "finished answer"}
        yield "done", {}

    monkeypatch.setattr("app.routers.chat.resolve_official_model", resolve_model)
    monkeypatch.setattr(type(client.app.state.services.runtime), "ask", ask)
    headers = auth(out["token"])
    response = client.post("/api/chat/ask", headers=headers, json={"text": "question"})
    assert response.status_code == 200, response.text
    frames = response.text.split("\n\n")
    updates = [(frame.splitlines()[0], json.loads(frame.split("data: ", 1)[1])["text"])
               for frame in frames if frame.startswith(("event: delta\n", "event: answer_replace\n"))]
    assert updates == [("event: delta", "draft "), ("event: delta", "answer"),
                       ("event: answer_replace", "finished answer")]
    done = next(json.loads(frame.split("data: ", 1)[1]) for frame in response.text.split("\n\n")
                if frame.startswith("event: done\n"))
    conversation = f"/api/chat/conversations/{done['conversation_id']}"
    message = client.get(conversation, headers=headers).json()["messages"][-1]
    assert (message["id"], message["content"]) == (done["message_id"], "finished answer")
    assert client.put(f"{conversation}/messages/{message['id']}/feedback", headers=headers,
                      json={"vote": "up"}).json() == {"feedback": "up", "feedback_categories": [], "feedback_detail": ""}
