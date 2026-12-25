"""SQLite storage for the independent web product.

One database file owns the whole web product: accounts, conversations,
usage events and upload bookkeeping. Nothing here is shared with the Desktop
gateway database.

Retention is part of the schema: ``conversations.purge_after`` is the exact
moment a conversation and every message below it must disappear.
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS official_submission_conversations (
    account_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    PRIMARY KEY (account_id, submission_id)
);

CREATE TABLE IF NOT EXISTS users (
    id             TEXT PRIMARY KEY,
    email          TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    display_name   TEXT NOT NULL DEFAULT '',
    role           TEXT NOT NULL DEFAULT 'user',
    status         TEXT NOT NULL DEFAULT 'active',
    token_version  INTEGER NOT NULL DEFAULT 1,
    created_at     INTEGER NOT NULL,
    last_login_at  INTEGER,
    quota_date     TEXT NOT NULL DEFAULT '',
    quota_tokens   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS conversations (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title          TEXT NOT NULL DEFAULT '',
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    purge_after    INTEGER NOT NULL,
    message_count  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations(user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_conversations_purge ON conversations(purge_after);

CREATE TABLE IF NOT EXISTS messages (
    id               TEXT PRIMARY KEY,
    conversation_id  TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role             TEXT NOT NULL,
    content          TEXT NOT NULL,
    citations_json   TEXT NOT NULL DEFAULT '[]',
    process_json     TEXT,
    has_image        INTEGER NOT NULL DEFAULT 0,
    tokens_in        INTEGER NOT NULL DEFAULT 0,
    tokens_out       INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at);

CREATE TABLE IF NOT EXISTS conversation_archive_groups (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_archive_members (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    group_id TEXT NOT NULL REFERENCES conversation_archive_groups(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_archive_members_group ON conversation_archive_members(group_id);
CREATE TRIGGER IF NOT EXISTS cleanup_empty_archive_group AFTER DELETE ON conversation_archive_members
BEGIN
    DELETE FROM conversation_archive_groups WHERE id = OLD.group_id
      AND NOT EXISTS (SELECT 1 FROM conversation_archive_members WHERE group_id = OLD.group_id);
END;
CREATE TRIGGER IF NOT EXISTS cleanup_moved_archive_group AFTER UPDATE OF group_id ON conversation_archive_members
WHEN OLD.group_id != NEW.group_id
BEGIN
    DELETE FROM conversation_archive_groups WHERE id = OLD.group_id
      AND NOT EXISTS (SELECT 1 FROM conversation_archive_members WHERE group_id = OLD.group_id);
END;
CREATE TABLE IF NOT EXISTS assistant_message_feedback (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    vote TEXT NOT NULL CHECK (vote IN ('up', 'down')),
    categories_json TEXT NOT NULL DEFAULT '[]',
    detail TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (message_id, user_id)
);

CREATE TABLE IF NOT EXISTS usage_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          TEXT NOT NULL,
    conversation_id  TEXT NOT NULL DEFAULT '',
    model            TEXT NOT NULL DEFAULT '',
    tokens_in        INTEGER NOT NULL DEFAULT 0,
    tokens_out       INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_user_time ON usage_events(user_id, created_at);

CREATE TABLE IF NOT EXISTS uploads (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    path         TEXT NOT NULL,
    mime         TEXT NOT NULL,
    size         INTEGER NOT NULL,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL,
    consumed_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_uploads_expiry ON uploads(expires_at);

CREATE TABLE IF NOT EXISTS invite_codes (
    id            TEXT PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    note          TEXT NOT NULL DEFAULT '',
    max_uses      INTEGER NOT NULL DEFAULT 100,
    used_count    INTEGER NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL,
    last_used_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_invites_active ON invite_codes(active, created_at);

CREATE TABLE IF NOT EXISTS email_codes (
    id          TEXT PRIMARY KEY,
    email       TEXT NOT NULL,
    purpose     TEXT NOT NULL,
    code_hash   TEXT NOT NULL,
    expires_at  INTEGER NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    used_at     INTEGER,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_codes_email ON email_codes(email, created_at);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL DEFAULT '',
    action      TEXT NOT NULL,
    target      TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_log(created_at);
"""


from .services.daily_allowance import SCHEMA as ALLOWANCE_SCHEMA
from .services.invitations import validate_ledger
from .services.reset_codes import SCHEMA as RESET_SCHEMA
from .services.sms_recovery import SCHEMA as SMS_RECOVERY_SCHEMA
from .services.response_preferences import SCHEMA as RESPONSE_PREFERENCES_SCHEMA


class Database:
    """Small connection factory; every call gets its own connection."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.invitation_ledger = os.environ.get("CITRUS_SHARED_INVITATIONS", "")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.path), timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def init(self) -> None:
        with self.connect() as connection:
            if self.invitation_ledger:
                connection.execute("PRAGMA synchronous = FULL")
                validate_ledger(connection, self.invitation_ledger)
            else:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript(SCHEMA + RESET_SCHEMA + ALLOWANCE_SCHEMA + SMS_RECOVERY_SCHEMA + RESPONSE_PREFERENCES_SCHEMA)
            self._migrate(connection)
            current = connection.execute("PRAGMA user_version").fetchone()[0]
            if current < SCHEMA_VERSION:
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        message_columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
        if "process_json" not in message_columns:
            connection.execute("ALTER TABLE messages ADD COLUMN process_json TEXT")
        feedback_columns = {row[1] for row in connection.execute("PRAGMA table_info(assistant_message_feedback)")}
        if "conversation_id" not in feedback_columns:
            connection.execute("ALTER TABLE assistant_message_feedback ADD COLUMN conversation_id TEXT"
                               " REFERENCES conversations(id) ON DELETE CASCADE")
            connection.execute("UPDATE assistant_message_feedback SET conversation_id ="
                               " (SELECT conversation_id FROM messages WHERE id = assistant_message_feedback.message_id)")
        if "updated_at" not in feedback_columns:
            connection.execute("ALTER TABLE assistant_message_feedback ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0")
            connection.execute("UPDATE assistant_message_feedback SET updated_at = ?", (now(),))
        if "categories_json" not in feedback_columns:
            connection.execute("ALTER TABLE assistant_message_feedback ADD COLUMN categories_json TEXT NOT NULL DEFAULT '[]'")
        if "detail" not in feedback_columns:
            connection.execute("ALTER TABLE assistant_message_feedback ADD COLUMN detail TEXT NOT NULL DEFAULT ''")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_feedback_conversation ON assistant_message_feedback(conversation_id)")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
        additions = {
            "username": "TEXT",
            "phone": "TEXT",
            "invite_code": "TEXT NOT NULL DEFAULT ''",
            "disabled_reason": "TEXT NOT NULL DEFAULT ''",
            "disabled_at": "INTEGER",
            "disabled_by": "TEXT NOT NULL DEFAULT ''",
        }
        for name, definition in additions.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username)"
            " WHERE username IS NOT NULL AND username != ''"
        )

        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone ON users(phone) WHERE phone IS NOT NULL"
        )

    # ---------------------------------------------------------------- helpers
    def fetch_one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(sql, params).fetchone()

    def fetch_all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.connect() as connection:
            return connection.execute(sql, params).fetchall()

    def execute(self, sql: str, params: tuple = ()) -> int:
        with self.connect() as connection:
            cursor = connection.execute(sql, params)
            return cursor.lastrowid or 0


def now() -> int:
    return int(time.time())
