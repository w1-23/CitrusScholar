"""Daily official-model submission allowance and token statistics."""

from __future__ import annotations

from datetime import datetime, timezone

from ..config import Settings
from ..db import Database, now
from ..services.users import User


from .daily_allowance import LIMIT, allowance


class QuotaService:
    def __init__(self, database: Database, settings: Settings):
        self.db = database
        self.settings = settings

    def summary(self, user: User) -> dict:
        with self.db.connect() as db:
            balance = allowance(db, user.id, datetime.now(timezone.utc))
        if balance.remaining is None:
            return {"limit": None, "used": None, "remaining": None,
                    "resets": "", "resets_at": None, "unlimited": True}
        return {
            "limit": LIMIT,
            "used": LIMIT - balance.remaining,
            "remaining": balance.remaining,
            "resets": "每日 00:00（北京时间）",
            "resets_at": balance.resets_at.isoformat(),
        }

    def record_usage(self, user: User, *, tokens_in: int, tokens_out: int, model: str, conversation_id: str = "") -> None:
        """Keep token statistics for operations; the quota itself counts accepted submissions."""
        if not (tokens_in or tokens_out):
            return
        self.db.execute(
            "INSERT INTO usage_events (user_id, conversation_id, model, tokens_in, tokens_out, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (user.id, conversation_id, model, tokens_in, tokens_out, now()),
        )
