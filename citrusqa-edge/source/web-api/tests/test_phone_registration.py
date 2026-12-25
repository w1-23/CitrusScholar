"""Web phone signup, the legacy compatibility path, and the schema upgrade."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sqlite3
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import now
from app.main import create_app
from app.services.invitations import SCHEMA, issue

TEST_PASSWORD = "test-password-web-registration"

class FakeSms:
    def __init__(self, realm):
        self.realm = realm

    def send(self, phone, out_id):
        return None

    def verify(self, phone, out_id, code):
        return code == "314159"



@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.delenv("CITRUS_SHARED_INVITATIONS", raising=False)
    monkeypatch.setattr("app.services.sms_recovery.AliyunSms", FakeSms)
    return replace(
        Settings.load(tmp_path / "absent.env"),
        runtime_dir=tmp_path,
        db_path=tmp_path / "web.sqlite3",
        frontend_dir=tmp_path / "dist",
        desktop_release_dir=tmp_path / "downloads",
        jwt_secret="test-web-registration-jwt",
        registration_per_hour=20,
        registration_mode="phone",
        daily_question_limit=10,
        bootstrap_admin_username="",
        bootstrap_admin_password="",
        academic_enabled=False,
        upstream_key="",
    )


def test_modes_require_independent_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CITRUSWEB_REGISTRATION_MODE", raising=False)
    monkeypatch.delenv("CITRUSWEB_DESKTOP_REGISTRATION_MODE", raising=False)
    env_file = tmp_path / "web.env"
    env_file.write_text("CITRUSWEB_REGISTRATION_MODE=invite\n", encoding="utf-8")
    config = Settings.load(env_file).public_site_config()
    assert config["registration_mode"] == config["desktop_registration_mode"] == "invite"

    monkeypatch.setenv("CITRUSWEB_REGISTRATION_MODE", "phone")
    config = Settings.load(env_file).public_site_config()
    assert config["registration_mode"] == "phone"
    assert config["desktop_registration_mode"] == "invite"
    assert config["invite_required"] is config["email_verification"] is False

    monkeypatch.delenv("CITRUSWEB_REGISTRATION_MODE")
    monkeypatch.setenv("CITRUSWEB_DESKTOP_REGISTRATION_MODE", "phone")
    config = Settings.load(env_file).public_site_config()
    assert config["registration_mode"] == "invite"
    assert config["desktop_registration_mode"] == "phone"


def test_phone_mode_needs_phone_but_leaves_the_shared_invitation_ledger_untouched(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    ledger_path = tmp_path / "invitations.sqlite3"
    with sqlite3.connect(ledger_path) as ledger:
        ledger.executescript(SCHEMA)
        invitation = issue(ledger, "root", now(), now() + 3600)
    monkeypatch.setenv("CITRUS_SHARED_INVITATIONS", str(ledger_path))

    with TestClient(create_app(settings)) as client:
        assert client.get("/api/site/config").json()["registration_mode"] == "phone"
        credentials = {"username": "web-phone", "password": TEST_PASSWORD}
        invite_only = client.post("/api/auth/register", json={**credentials, "invite": invitation.code})
        assert invite_only.status_code == 400
        assert invite_only.json()["error"]["code"] == "phone_required"

        invalid = client.post("/api/auth/register", json={**credentials, "phone": "+1 138-0000-0000"})
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "invalid_phone"
        no_username = client.post("/api/auth/register", json={"phone": "13800000000", "password": TEST_PASSWORD})
        assert no_username.status_code == 400
        assert no_username.json()["error"]["code"] == "invalid_username"
        no_password = client.post("/api/auth/register", json={"phone": "13800000000", "username": "web-phone"})
        assert no_password.status_code == 422
        assert no_password.json()["error"]["detail"]["fields"] == ["password"]

        without_code = client.post("/api/auth/register", json={**credentials, "phone": "(+86) 138-0000-0000"})
        assert without_code.status_code == 400 and without_code.json()["error"]["code"] == "invalid_sms_code"
        assert client.post("/api/auth/register/sms/send", json={"phone": "13800000000"}).status_code == 200
        registered = client.post("/api/auth/register", json={**credentials, "phone": "(+86) 138-0000-0000", "code": "314159"})
        assert registered.status_code == 200
        account = registered.json()
        assert account["user"]["email"] == ""
        assert "phone" not in account["user"]
        assert account["quota"]["remaining"] == 10
        for index, alias in enumerate(("13800000000", "8613800000000", "0086 13800000000")):
            duplicate = client.post(
                "/api/auth/register", json={**credentials, "username": f"duplicate-{index}", "phone": alias},
            )
            assert duplicate.status_code == 400
            assert duplicate.json()["error"]["code"] == "invalid_sms_code"
        assert client.post("/api/auth/verification/send", json={"email": "fixture@example.test"}).status_code == 403

    with sqlite3.connect(settings.db_path) as database:
        assert database.execute("SELECT phone, invite_code FROM users").fetchall() == [("+8613800000000", "")]
    with sqlite3.connect(ledger_path) as ledger:
        assert ledger.execute("SELECT COUNT(*) FROM invitation_redemptions").fetchone()[0] == 0


def test_concurrent_requests_claim_the_number_once(settings: Settings):
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/auth/register/sms/send", json={"phone": "13900000000"}).status_code == 200
        simultaneous = Barrier(2)

        def register(index_and_number):
            index, number = index_and_number
            simultaneous.wait(timeout=10)
            return client.post(
                "/api/auth/register", json={"username": f"web-race-{index}", "phone": number, "password": TEST_PASSWORD, "code": "314159"},
            )

        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(register, enumerate(("13900000000", "+86 (139) 0000 0000"))))
        successes = [response for response in responses if response.status_code == 200]
        rejected = [response for response in responses if response.status_code != 200]
        assert len(successes) == len(rejected) == 1
        assert (rejected[0].status_code, rejected[0].json()["error"]["code"]) in {
            (400, "invalid_sms_code"), (409, "phone_taken"),
        }
    with sqlite3.connect(settings.db_path) as database:
        assert database.execute("SELECT phone FROM users").fetchall() == [("+8613900000000",)]


def test_legacy_logins_survive_migration_and_phone_signup_survives_mode_rollback(settings: Settings):
    legacy = replace(settings, registration_mode="invite")
    with TestClient(create_app(legacy)) as client:
        invitation = client.app.state.services.invites.create("test", max_uses=1).code
        registered = client.post("/api/auth/register", json={
            "username": "legacy-user", "email": "legacy@example.test", "password": TEST_PASSWORD, "invite": invitation,
        })
        assert registered.status_code == 200
        legacy_id = registered.json()["user"]["id"]

    # Recreate the prior version of the users schema on the existing data, then start with the phone release.
    with sqlite3.connect(settings.db_path) as database:
        database.execute("DROP INDEX idx_users_phone")
        database.execute("ALTER TABLE users DROP COLUMN phone")
        database.execute("PRAGMA user_version=1")

    with TestClient(create_app(settings)) as client:
        for identifier in ("LEGACY-USER", "legacy@example.test"):
            login = client.post("/api/auth/login", json={"identifier": identifier, "password": TEST_PASSWORD})
            assert login.status_code == 200
            assert login.json()["user"]["id"] == legacy_id
        assert client.post("/api/auth/register/sms/send", json={"phone": "18800000000"}).status_code == 200
        registered = client.post("/api/auth/register", json={
            "username": "phone-user", "phone": "18800000000", "password": TEST_PASSWORD, "code": "314159",
        })
        assert registered.status_code == 200
        phone_id = registered.json()["user"]["id"]

    with TestClient(create_app(legacy)) as client:
        login = client.post("/api/auth/login", json={"identifier": "PHONE-USER", "password": TEST_PASSWORD})
        assert login.status_code == 200
        assert login.json()["user"]["id"] == phone_id
        assert client.get("/api/site/config").json()["registration_mode"] == "invite"
        without_invite = client.post("/api/auth/register", json={
            "username": "rollback-user", "phone": "18800000001", "password": TEST_PASSWORD,
        })
        assert without_invite.status_code == 400
        assert without_invite.json()["error"]["code"] == "invite_required"
