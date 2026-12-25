"""Short-lived administrator-issued reset codes stored in each edition's account DB."""

import hashlib
import secrets
import sqlite3

RESET_LIFETIME_SECONDS = 15 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS administrator_reset_codes (
    account_id TEXT PRIMARY KEY,
    code_digest TEXT NOT NULL UNIQUE,
    issued_by TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);
"""


def _digest(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def issue_reset_code(db: sqlite3.Connection, account_id: str, admin_id: str, now: int) -> str:
    if not db.in_transaction:
        raise RuntimeError("Issuance must run in a write transaction")
    if not account_id or not admin_id:
        raise ValueError("An account and an administrator are required")
    code = "RESET-" + secrets.token_urlsafe(24)
    db.execute(
        "INSERT INTO administrator_reset_codes "
        "(account_id, code_digest, issued_by, expires_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(account_id) DO UPDATE SET code_digest=excluded.code_digest, "
        "issued_by=excluded.issued_by, expires_at=excluded.expires_at, used_at=NULL",
        (account_id, _digest(code), admin_id, now + RESET_LIFETIME_SECONDS),
    )
    return code


def consume_reset_code(db: sqlite3.Connection, account_id: str, code: str, now: int) -> bool:
    """Consume inside the same transaction that changes the hash and revokes sessions."""
    if not db.in_transaction:
        raise RuntimeError("Redemption must run in the password reset transaction")
    if not account_id or not code.startswith("RESET-") or len(code) > 128:
        return False
    result = db.execute(
        "UPDATE administrator_reset_codes SET used_at=? WHERE account_id=? AND code_digest=? "
        "AND expires_at>? AND used_at IS NULL",
        (now, account_id, _digest(code), now),
    )
    return result.rowcount == 1
