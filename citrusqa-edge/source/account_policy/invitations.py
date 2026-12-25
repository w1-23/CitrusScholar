"""Shared invitation ledger. Account records stay in their respective applications."""

from dataclasses import dataclass
import hashlib
import secrets
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS shared_invitations (
    id TEXT PRIMARY KEY,
    code_digest TEXT NOT NULL UNIQUE,
    issued_by TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS invitation_redemptions (
    invitation_id TEXT NOT NULL REFERENCES shared_invitations(id),
    edition TEXT NOT NULL CHECK (edition IN ('web', 'desktop')),
    account_id TEXT NOT NULL,
    redeemed_at INTEGER NOT NULL,
    PRIMARY KEY (invitation_id, edition)
);
"""


@dataclass(frozen=True)
class IssuedInvitation:
    id: str
    code: str
    expires_at: int


def _digest(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def issue(db: sqlite3.Connection, admin_id: str, now: int, expires_at: int) -> IssuedInvitation:
    if not admin_id or expires_at <= now:
        raise ValueError("An administrator and future expiry are required")
    invitation = IssuedInvitation(secrets.token_hex(16), "CQ-" + secrets.token_urlsafe(24), expires_at)
    db.execute(
        "INSERT INTO shared_invitations (id, code_digest, issued_by, issued_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (invitation.id, _digest(invitation.code), admin_id, now, expires_at),
    )
    return invitation


def revoke(db: sqlite3.Connection, invitation_id: str, now: int) -> bool:
    result = db.execute(
        "UPDATE shared_invitations SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
        (now, invitation_id),
    )
    return result.rowcount == 1


def attach_ledger(db: sqlite3.Connection, filename: str) -> None:
    """Use a rollback journal on each file for crash-atomic multi-file commits."""
    from pathlib import Path

    if db.in_transaction:
        raise RuntimeError("Attach the invitation database before starting registration")
    path = Path(filename).resolve(strict=True)
    main = next(Path(row[2]) for row in db.execute("PRAGMA database_list") if row[1] == "main")
    if not path.is_file() or path.samefile(main):
        raise RuntimeError("The invitation ledger must be a separate database file")
    db.execute("ATTACH DATABASE ? AS invitation_ledger", (str(path),))
    for schema in ("main", "invitation_ledger"):
        journal, = db.execute(f"PRAGMA {schema}.journal_mode").fetchone()
        synchronous, = db.execute(f"PRAGMA {schema}.synchronous").fetchone()
        if journal.lower() != "delete" or synchronous < 2:
            raise RuntimeError("Invitation integration requires DELETE journals and FULL synchronization")


def validate_ledger(db: sqlite3.Connection, filename: str) -> None:
    attach_ledger(db, filename)
    db.execute("SELECT id, code_digest, expires_at, revoked_at FROM invitation_ledger.shared_invitations LIMIT 0")
    db.execute("SELECT invitation_id, edition, account_id, redeemed_at FROM invitation_ledger.invitation_redemptions LIMIT 0")
    db.execute("DETACH DATABASE invitation_ledger")


def redeem(db: sqlite3.Connection, code: str, edition: str, account_id: str, now: int, *, attached: bool = False) -> bool:
    """Claim within the caller's write transaction; never commit account creation here."""
    if edition not in {"web", "desktop"} or not account_id:
        raise ValueError("A known edition and an account identifier are required")
    if not db.in_transaction:
        raise RuntimeError("Registration must own the write transaction")
    if not code.strip() or len(code) > 128:
        return False
    schema = "invitation_ledger" if attached else "main"
    result = db.execute(
        f"INSERT INTO {schema}.invitation_redemptions(invitation_id, edition, account_id, redeemed_at) "
        f"SELECT id, ?, ?, ? FROM {schema}.shared_invitations "
        "WHERE code_digest = ? AND expires_at > ? AND revoked_at IS NULL "
        "ON CONFLICT(invitation_id, edition) DO NOTHING",
        (edition, account_id, now, _digest(code), now),
    )
    return result.rowcount == 1
