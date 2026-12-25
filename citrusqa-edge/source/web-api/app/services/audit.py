"""Minimal audit trail: metadata only, never question or answer text."""

from __future__ import annotations

import json

from ..db import Database, now


class AuditLog:
    def __init__(self, database: Database):
        self.db = database

    def record(self, action: str, *, user_id: str = "", target: str = "", detail: dict | None = None) -> None:
        try:
            self.db.execute(
                "INSERT INTO audit_log (user_id, action, target, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, action[:60], target[:160], json.dumps(detail or {}, ensure_ascii=False)[:2000], now()),
            )
        except Exception:
            # Auditing must never break a request path.
            pass
