"""Daily token accounting and limits."""

from __future__ import annotations

import datetime as _dt

from ..db import Database, now
from ..errors import ApiError


class Quota:
    def __init__(self, db: Database, default_limit: int = 0):
        self._db = db
        self._default_limit = default_limit

    @staticmethod
    def day() -> str:
        return _dt.date.today().isoformat()

    def used_today(self, user_id: str) -> int:
        rows = self._db.query(
            "SELECT COALESCE(SUM(total_tokens),0) AS used FROM usage_records WHERE user_id=? AND day=?",
            (user_id, self.day()),
        )
        return int(rows[0]["used"] if rows else 0)

    def limit_for(self, user_id: str) -> int:
        rows = self._db.query("SELECT daily_token_limit FROM users WHERE id=?", (user_id,))
        if not rows:
            return self._default_limit
        value = int(rows[0]["daily_token_limit"] or 0)
        return value or self._default_limit

    def ensure_capacity(self, user_id: str) -> None:
        limit = self.limit_for(user_id)
        if limit > 0 and self.used_today(user_id) >= limit:
            raise ApiError("quota_exceeded", "今日额度已用完，请明日再试", 429)

    def record(self, *, user_id: str, model: str, usage: dict | None, request_id: str = "") -> None:
        usage = usage or {}
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or (prompt + completion))
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO usage_records(user_id,day,kind,model,prompt_tokens,completion_tokens,total_tokens,request_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (user_id, self.day(), "chat", model, prompt, completion, total, request_id, now()),
            )

    def summary(self, user_id: str) -> dict:
        used = self.used_today(user_id)
        limit = self.limit_for(user_id)
        return {
            "day": self.day(),
            "used_tokens": used,
            "daily_limit": limit,
            "remaining_tokens": max(limit - used, 0) if limit else None,
        }
