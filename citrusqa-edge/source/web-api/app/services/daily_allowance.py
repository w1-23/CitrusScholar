"""Atomic daily allowance for user submissions using official models, independent of chat history."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
import sqlite3

BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")
LIMIT = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS official_model_submissions (
    account_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    beijing_day TEXT NOT NULL,
    PRIMARY KEY (account_id, submission_id)
);
CREATE INDEX IF NOT EXISTS official_model_submissions_by_day
    ON official_model_submissions(account_id, beijing_day);
"""


@dataclass(frozen=True)
class Allowance:
    remaining: int | None
    resets_at: datetime


@dataclass(frozen=True)
class Reservation:
    state: str
    allowance: Allowance


def _day(now: datetime) -> tuple[str, datetime]:
    if now.utcoffset() is None:
        raise ValueError("An aware timestamp is required")
    local = now.astimezone(BEIJING)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return local.date().isoformat(), midnight + timedelta(days=1)


def _remaining(db: sqlite3.Connection, account_id: str, day: str) -> int | None:
    if account_id and account_id == os.environ.get("CITRUSWEB_UNLIMITED_OFFICIAL_ACCOUNT_ID", "").strip():
        return None
    used, = db.execute(
        "SELECT COUNT(*) FROM official_model_submissions WHERE account_id = ? AND beijing_day = ?",
        (account_id, day),
    ).fetchone()
    return max(0, LIMIT - used)


def allowance(db: sqlite3.Connection, account_id: str, now: datetime) -> Allowance:
    day, resets_at = _day(now)
    return Allowance(_remaining(db, account_id, day), resets_at)


def claim_submission(db: sqlite3.Connection, account_id: str, submission_id: str, now: datetime) -> Reservation:
    """Record the submission inside the caller’s BEGIN IMMEDIATE transaction."""
    if not db.in_transaction:
        raise RuntimeError("Submission requires a write transaction")
    if not account_id or not submission_id:
        raise ValueError("Account and submission identifiers are required")
    day, resets_at = _day(now)
    duplicate = db.execute(
        "SELECT 1 FROM official_model_submissions WHERE account_id = ? AND submission_id = ?",
        (account_id, submission_id),
    ).fetchone()
    remaining = _remaining(db, account_id, day)
    if duplicate:
        state = "duplicate"
    elif remaining == 0:
        state = "exhausted"
    else:
        db.execute(
            "INSERT INTO official_model_submissions (account_id, submission_id, beijing_day) VALUES (?, ?, ?)",
            (account_id, submission_id, day),
        )
        if remaining is not None:
            remaining -= 1
        state = "reserved"
    return Reservation(state, Allowance(remaining, resets_at))


def reserve(db: sqlite3.Connection, account_id: str, submission_id: str, now: datetime) -> Reservation:
    """Reserve once when the server accepts a user submission."""
    db.execute("BEGIN IMMEDIATE")
    with db:
        return claim_submission(db, account_id, submission_id, now)
