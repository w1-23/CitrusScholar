"""Invitation, account takedown and queue tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace as dc_replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.errors import ApiError
from app.main import create_app
from app.security import issue_token
from app.services.queue import AskQueue


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    base = Settings.load()
    return dc_replace(
        base,
        runtime_dir=tmp_path,
        db_path=tmp_path / "web.sqlite3",
        frontend_dir=tmp_path / "dist",
        jwt_secret="test-secret",
        internal_token="test-internal",
        registration_mode="invite",
        daily_question_limit=10,
        academic_enabled=False,
        upstream_key="",
        bootstrap_admin_username="",
        bootstrap_admin_password="",
    )


@pytest.fixture()
def client(settings: Settings) -> TestClient:
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def invite(client: TestClient, *, max_uses: int = 100) -> str:
    return client.app.state.services.invites.create("test", max_uses=max_uses).code


def admin_headers(client: TestClient) -> dict:
    state = client.app.state.services
    admin = state.users.ensure_admin("root", "RootPassw0rd!")
    assert admin is not None
    token, _ = issue_token(state.settings.jwt_secret, admin.id, admin.token_version, 600, role="admin")
    return {"Authorization": f"Bearer {token}"}


def test_registration_requires_a_valid_invite(client: TestClient) -> None:
    missing = client.post("/api/auth/register", json={"email": "x@example.com", "password": "Passw0rd!test"})
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "invite_required"

    bad = client.post(
        "/api/auth/register",
        json={"email": "x@example.com", "password": "Passw0rd!test", "invite": "CS-NOPE-NOPE"},
    )
    assert bad.status_code == 403
    assert bad.json()["error"]["message"] == "该邀请码已失效"


def test_invite_stops_after_its_limit(client: TestClient) -> None:
    code = invite(client, max_uses=2)
    for index in range(2):
        response = client.post(
            "/api/auth/register",
            json={"email": f"cap{index}@example.com", "password": "Passw0rd!test", "invite": code},
        )
        assert response.status_code == 200, response.text
    third = client.post(
        "/api/auth/register",
        json={"email": "cap2@example.com", "password": "Passw0rd!test", "invite": code},
    )
    assert third.status_code == 403
    assert third.json()["error"]["message"] == "该邀请码已失效"


def test_username_login(client: TestClient) -> None:
    code = invite(client)
    created = client.post(
        "/api/auth/register",
        json={"email": "named@example.com", "password": "Passw0rd!test", "invite": code, "username": "alice"},
    )
    assert created.status_code == 200
    assert created.json()["user"]["username"] == "alice"
    login = client.post("/api/auth/login", json={"identifier": "alice", "password": "Passw0rd!test"})
    assert login.status_code == 200


def test_admin_can_kick_and_restore(client: TestClient) -> None:
    code = invite(client)
    created = client.post(
        "/api/auth/register",
        json={"email": "kick@example.com", "password": "Passw0rd!test", "invite": code},
    )
    assert created.status_code == 200
    user_token = created.json()["token"]
    headers = admin_headers(client)
    state = client.app.state.services
    victim = state.users.by_email("kick@example.com")
    assert victim is not None

    assert client.get("/api/admin/users", headers={"Authorization": f"Bearer {user_token}"}).status_code == 403
    assert client.get("/api/admin/users", headers=headers).status_code == 200

    disabled = client.post(
        f"/api/admin/users/{victim.id}/status", headers=headers, json={"status": "disabled", "reason": "测试踢出"}
    )
    assert disabled.status_code == 200
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {user_token}"}).status_code == 401
    blocked = client.post(
        "/api/auth/login", json={"identifier": "kick@example.com", "password": "Passw0rd!test"}
    )
    assert blocked.status_code == 403
    assert "测试踢出" in blocked.json()["error"]["message"]

    restored = client.post(f"/api/admin/users/{victim.id}/status", headers=headers, json={"status": "active"})
    assert restored.status_code == 200
    assert client.post(
        "/api/auth/login", json={"identifier": "kick@example.com", "password": "Passw0rd!test"}
    ).status_code == 200


def test_admin_invite_management(client: TestClient) -> None:
    headers = admin_headers(client)
    created = client.post("/api/admin/invites", headers=headers, json={"note": "批次一", "max_uses": 100})
    assert created.status_code == 200
    row = created.json()["invite"]
    assert row["max_uses"] == 100 and row["remaining"] == 100 and row["active"] is True

    revoked = client.post(f"/api/admin/invites/{row['id']}/revoke", headers=headers)
    assert revoked.status_code == 200
    listing = client.get("/api/admin/invites", headers=headers).json()["invites"]
    assert any(item["id"] == row["id"] and item["active"] is False for item in listing)

    overview = client.get("/api/admin/overview", headers=headers).json()
    assert overview["queue"]["limit"] >= 1
    assert overview["invites"]["total"] >= 1


def test_queue_rejects_when_full() -> None:
    async def scenario() -> None:
        settings = dc_replace(Settings.load(), concurrency_limit=1, queue_size=0, queue_timeout=0.2)
        queue = AskQueue(settings)
        await queue.acquire()
        try:
            with pytest.raises(ApiError) as excinfo:
                await queue.acquire()
            assert excinfo.value.code == "system_busy"
            assert excinfo.value.message == "系统繁忙，请稍后再试"
        finally:
            queue.release()
        assert queue.snapshot()["active"] == 0

    asyncio.run(scenario())


def test_queue_serves_after_release() -> None:
    async def scenario() -> None:
        settings = dc_replace(Settings.load(), concurrency_limit=1, queue_size=4, queue_timeout=1.0)
        queue = AskQueue(settings)
        await queue.acquire()
        waiter = asyncio.create_task(queue.acquire())
        await asyncio.sleep(0.05)
        assert queue.snapshot()["waiting"] == 1
        queue.release()
        await waiter
        assert queue.snapshot()["active"] == 1
        queue.release()

    asyncio.run(scenario())
