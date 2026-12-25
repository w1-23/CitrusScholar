"""Process-wide service container built once at startup."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, replace

from .audit import AuditLog
from .config import Settings, load_settings
from .db import Database
from .knowledge.engine import get_engine
from .services.academic import search as academic_search
from .services.quota import Quota
from .services.upstream import UpstreamGateway
from .services.users import UserStore
from .services.websearch import WebTools


@dataclass(slots=True)
class AppState:
    settings: Settings
    db: Database
    users: UserStore
    quota: Quota
    upstream: UpstreamGateway
    audit: AuditLog
    web: WebTools

    @property
    def engine(self):
        return get_engine(self.settings)


def build_state(settings: Settings | None = None) -> AppState:
    settings = settings or load_settings()
    settings.ensure_runtime()
    if not settings.jwt_secret:
        key_file = settings.runtime_dir / "jwt.key"
        if key_file.is_file():
            secret = key_file.read_text(encoding="utf-8").strip()
        else:
            secret = secrets.token_urlsafe(48)
            key_file.write_text(secret, encoding="utf-8")
            key_file.chmod(0o600)
        settings = replace(settings, jwt_secret=secret)
    db = Database(settings.db_path)
    users = UserStore(db)
    if settings.bootstrap_admin:
        generated = users.ensure_admin(
            settings.bootstrap_admin, os.environ.get("CITRUS_V3_BOOTSTRAP_PASSWORD", "").strip()
        )
        if generated:
            secret_file = settings.runtime_dir / "bootstrap-admin.txt"
            secret_file.write_text(f"username={settings.bootstrap_admin}\npassword={generated}\n", encoding="utf-8")
            secret_file.chmod(0o600)
    return AppState(
        settings=settings,
        db=db,
        users=users,
        quota=Quota(db, settings.daily_token_limit),
        upstream=UpstreamGateway(settings),
        audit=AuditLog(db),
        web=WebTools(settings),
    )


__all__ = ["AppState", "build_state", "academic_search"]
