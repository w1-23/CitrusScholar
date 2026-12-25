"""Append-only audit log for privileged and billable actions."""

from __future__ import annotations

import json

from .db import Database, now


class AuditLog:
    def __init__(self, db: Database):
        self._db = db

    def record(self, action: str, *, user_id: str = "", target: str = "", status: int = 200, detail: dict | None = None) -> None:
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO audit_log(at,user_id,action,target,status,detail) VALUES(?,?,?,?,?,?)",
                (now(), user_id, action, target, status, json.dumps(detail or {}, ensure_ascii=False)[:2000]),
            )

    def recent(self, limit: int = 50) -> list[dict]:
        rows = self._db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(row) for row in rows]
