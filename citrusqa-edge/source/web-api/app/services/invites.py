"""Invitation codes.

One code admits a fixed number of accounts (100 by default). Consumption is
atomic with account creation, so a code can never be over-used by a race and a
failed registration never burns a slot.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass

from ..config import Settings
from ..db import Database, now
from ..errors import ApiError

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _random_code() -> str:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    return f"CS-{raw[:4]}-{raw[4:]}"


@dataclass(frozen=True, slots=True)
class Invite:
    id: str
    code: str
    note: str
    max_uses: int
    used_count: int
    active: int
    created_by: str
    created_at: int
    last_used_at: int | None

    def public(self) -> dict:
        return {
            "id": self.id,
            "code": self.code,
            "note": self.note,
            "max_uses": self.max_uses,
            "used_count": self.used_count,
            "remaining": max(0, self.max_uses - self.used_count),
            "active": bool(self.active),
            "created_by": self.created_by,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
        }


def _row(row: sqlite3.Row) -> Invite:
    return Invite(
        id=row["id"],
        code=row["code"],
        note=row["note"],
        max_uses=row["max_uses"],
        used_count=row["used_count"],
        active=row["active"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
    )


def consume_invite(connection: sqlite3.Connection, code: str) -> Invite:
    """Validate and consume one slot inside an open transaction."""
    value = (code or "").strip().upper()
    if not value:
        raise ApiError("invite_required", "需要邀请码才能注册", 400)
    row = connection.execute("SELECT * FROM invite_codes WHERE code = ?", (value,)).fetchone()
    if row is None or not row["active"]:
        raise ApiError("invite_invalid", "该邀请码已失效", 403)
    if row["used_count"] >= row["max_uses"]:
        raise ApiError("invite_exhausted", "该邀请码已失效", 403)
    cursor = connection.execute(
        "UPDATE invite_codes SET used_count = used_count + 1, last_used_at = ?"
        " WHERE id = ? AND used_count < max_uses",
        (now(), row["id"]),
    )
    if cursor.rowcount != 1:
        raise ApiError("invite_exhausted", "该邀请码已失效", 403)
    return _row(row)


class InviteService:
    def __init__(self, database: Database, settings: Settings):
        self.db = database
        self.settings = settings

    def create(self, created_by: str, *, note: str = "", max_uses: int | None = None) -> Invite:
        limit = max_uses if max_uses is not None else self.settings.invite_max_uses
        limit = max(1, min(int(limit), 10_000))
        for _ in range(5):
            code = _random_code()
            try:
                self.db.execute(
                    "INSERT INTO invite_codes (id, code, note, max_uses, used_count, active, created_by, created_at)"
                    " VALUES (?, ?, ?, ?, 0, 1, ?, ?)",
                    ("inv_" + secrets.token_hex(8), code, note[:80], limit, created_by[:64], now()),
                )
            except sqlite3.IntegrityError:
                continue
            row = self.db.fetch_one("SELECT * FROM invite_codes WHERE code = ?", (code,))
            assert row is not None
            return _row(row)
        raise ApiError("invite_create_failed", "邀请码生成失败，请重试", 500)

    def list(self, limit: int = 100) -> list[Invite]:
        rows = self.db.fetch_all(
            "SELECT * FROM invite_codes ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 500)),)
        )
        return [_row(row) for row in rows]

    def revoke(self, invite_id: str) -> None:
        row = self.db.fetch_one("SELECT id FROM invite_codes WHERE id = ?", (invite_id,))
        if row is None:
            raise ApiError("invite_missing", "邀请码不存在", 404)
        self.db.execute("UPDATE invite_codes SET active = 0 WHERE id = ?", (invite_id,))

    def stats(self) -> dict:
        row = self.db.fetch_one(
            "SELECT COUNT(*) AS total, SUM(active) AS active, SUM(used_count) AS used FROM invite_codes"
        )
        return {
            "total": int(row["total"] or 0) if row else 0,
            "active": int(row["active"] or 0) if row else 0,
            "used": int(row["used"] or 0) if row else 0,
            "max_uses": self.settings.invite_max_uses,
        }
