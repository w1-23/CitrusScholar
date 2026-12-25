"""SQLite storage for accounts, usage and audit.

PostgreSQL stays the production target in the specification. This module owns the
only direct SQL, so a PostgreSQL repository can replace it without touching routes.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .services.daily_allowance import SCHEMA as ALLOWANCE_SCHEMA
from .services.invitations import validate_ledger
from .services.desktop_submission import SCHEMA as SUBMISSION_SCHEMA
from .services.reset_codes import SCHEMA as RESET_SCHEMA
from .services.sms_recovery import SCHEMA as SMS_RECOVERY_SCHEMA

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',
  status TEXT NOT NULL DEFAULT 'active',
  created_at INTEGER NOT NULL,
  last_login_at INTEGER,
  daily_token_limit INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS account_phones(
  account_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  phone TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS account_session_versions(
  account_id TEXT PRIMARY KEY REFERENCES users(id),
  version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS invites(
  code TEXT PRIMARY KEY,
  created_by TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  used_by TEXT,
  used_at INTEGER,
  note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS usage_records(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT NOT NULL,
  day TEXT NOT NULL,
  kind TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens INTEGER NOT NULL DEFAULT 0,
  request_id TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_user_day ON usage_records(user_id, day);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at INTEGER NOT NULL,
  user_id TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  status INTEGER NOT NULL DEFAULT 200,
  detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS recovery_codes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT NOT NULL,
  code_hash TEXT NOT NULL UNIQUE,
  created_at INTEGER NOT NULL,
  used_at INTEGER
);
CREATE TABLE IF NOT EXISTS releases(
  id TEXT PRIMARY KEY,
  channel TEXT NOT NULL DEFAULT 'stable',
  platform TEXT NOT NULL,
  version TEXT NOT NULL,
  url TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT '',
  published_at INTEGER NOT NULL
);
"""


class Database:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.invitation_ledger = os.environ.get("CITRUS_SHARED_INVITATIONS", "")
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            if self.invitation_ledger:
                validate_ledger(conn, self.invitation_ledger)
            conn.executescript(SCHEMA + RESET_SCHEMA + ALLOWANCE_SCHEMA + SMS_RECOVERY_SCHEMA + SUBMISSION_SCHEMA)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        if self.invitation_ledger:
            conn.execute("PRAGMA synchronous=FULL")
        else:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def session(self):
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def write(self):
        with self._lock, self.session() as conn:
            yield conn

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.session() as conn:
            return list(conn.execute(sql, params))


def now() -> int:
    return int(time.time())
