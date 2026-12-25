"""Administrator accounts and short-lived sessions, outside both product databases."""

import argparse
from contextlib import contextmanager
import getpass
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

SESSION_SECONDS = 8 * 60 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS operators (
    name TEXT PRIMARY KEY,
    salt BLOB NOT NULL,
    proof BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS operator_sessions (
    digest BLOB PRIMARY KEY,
    operator TEXT NOT NULL REFERENCES operators(name) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
);
"""


def _proof(credential: str, salt: bytes) -> bytes:
    return hashlib.scrypt(credential.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


class Operators:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        flags = os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW
        descriptor = os.open(self.path, flags, 0o600)
        try:
            if os.fstat(descriptor).st_mode & 0o077:
                raise PermissionError("Console database must be private")
        finally:
            os.close(descriptor)
        with self.connect() as db:
            db.executescript(SCHEMA)

    def has_operator(self) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM operators LIMIT 1").fetchone() is not None

    def add(self, name: str, credential: str):
        if not re.fullmatch(r"[a-zA-Z0-9._-]{3,48}", name) or not 14 <= len(credential) <= 128:
            raise ValueError("Use a 3–48 character login and a 14–128 character password")
        salt = secrets.token_bytes(16)
        with self.connect() as db:
            db.execute("INSERT INTO operators VALUES(?,?,?)", (name.lower(), salt, _proof(credential, salt)))

    def login(self, name: str, credential: str) -> str | None:
        if len(credential) > 128 or len(name) > 48:
            return None
        with self.connect() as db:
            row = db.execute("SELECT salt,proof FROM operators WHERE name=?", (name.lower(),)).fetchone()
            salt, expected = row or (b"\0" * 16, b"\0" * 32)
            if not hmac.compare_digest(_proof(credential, salt), expected) or row is None:
                return None
            token = secrets.token_urlsafe(32)
            now = int(time.time())
            db.execute("DELETE FROM operator_sessions WHERE expires_at<=?", (now,))
            db.execute("INSERT INTO operator_sessions VALUES(?,?,?)", (_digest(token), name.lower(), now + SESSION_SECONDS))
            return token

    def session(self, token: str) -> str | None:
        if not token or len(token) != 43:
            return None
        with self.connect() as db:
            row = db.execute("SELECT operator FROM operator_sessions WHERE digest=? AND expires_at>?",
                             (_digest(token), int(time.time()))).fetchone()
            return row[0] if row else None

    def logout(self, token: str):
        with self.connect() as db:
            db.execute("DELETE FROM operator_sessions WHERE digest=?", (_digest(token),))


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def main():
    parser = argparse.ArgumentParser(description="Create a private console administrator")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--add", required=True, metavar="USERNAME")
    args = parser.parse_args()
    if not os.isatty(0):
        parser.error("Enter the console credential from an interactive terminal")
    credential = getpass.getpass("Console password: ")
    if credential != getpass.getpass("Repeat password: "):
        parser.error("Passwords differ")
    store = Operators(args.database)
    store.initialize()
    try:
        store.add(args.add, credential)
    except (ValueError, sqlite3.IntegrityError) as error:
        parser.error(str(error))
    print("Console administrator created")


if __name__ == "__main__":
    main()
