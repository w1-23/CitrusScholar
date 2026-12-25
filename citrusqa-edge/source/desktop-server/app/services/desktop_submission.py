"""Bind official desktop model calls to a user's submitted input."""

import hashlib
import json
import re
import sqlite3

from .daily_allowance import claim_submission

SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_submission_inputs (
    account_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    PRIMARY KEY (account_id, submission_id)
);
"""


def admit(db: sqlite3.Connection, account_id: str, submission_id: str, messages: list[dict], now) -> str:
    if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", submission_id):
        return "invalid"
    latest = next((message for message in reversed(messages) if message.get("role") == "user"), None)
    if latest is None or latest.get("content") is None:
        return "invalid"
    content = json.dumps(latest["content"], ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(content.encode("ascii")).hexdigest()
    db.execute("BEGIN IMMEDIATE")
    with db:
        previous = db.execute(
            "SELECT content_digest FROM desktop_submission_inputs WHERE account_id=? AND submission_id=?",
            (account_id, submission_id),
        ).fetchone()
        if previous is not None:
            return "continuation" if previous[0] == digest else "mismatch"
        result = claim_submission(db, account_id, submission_id, now)
        if result.state != "reserved":
            return result.state
        db.execute("INSERT INTO desktop_submission_inputs VALUES (?, ?, ?)", (account_id, submission_id, digest))
        return "accepted"
