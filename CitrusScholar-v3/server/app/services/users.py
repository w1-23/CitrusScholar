"""Account persistence. Routes never touch SQL directly."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from ..db import Database, now
from ..errors import ApiError, forbidden
from ..security import hash_password, new_invite_code, verify_password


@dataclass(frozen=True, slots=True)
class User:
    id: str
    username: str
    display_name: str
    role: str
    status: str
    daily_token_limit: int

    def public(self) -> dict:
        return {
            "user_id": self.id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "status": self.status,
        }


class UserStore:
    def __init__(self, db: Database):
        self._db = db

    def by_id(self, user_id: str) -> User | None:
        rows = self._db.query("SELECT * FROM users WHERE id=?", (user_id,))
        return _user(rows[0]) if rows else None

    def by_username(self, username: str) -> tuple[User, str] | None:
        rows = self._db.query("SELECT * FROM users WHERE username=?", (username.strip().lower(),))
        return (_user(rows[0]), rows[0]["password_hash"]) if rows else None

    def register(self, username: str, password: str, invite: str | None, invite_required: bool) -> User:
        name = _clean_username(username)
        password_hash = hash_password(password)
        user = User(uuid.uuid4().hex, name, name, "user", "active", 0)
        with self._db.write() as conn:
            taken = conn.execute("SELECT 1 FROM invites WHERE code=? AND used_by IS NOT NULL", (_upper(invite),)).fetchone()
            if invite_required:
                row = conn.execute("SELECT * FROM invites WHERE code=?", (_upper(invite),)).fetchone()
                if row is None:
                    raise ApiError("invite_invalid", "邀请码无效", 403)
                if row["used_by"]:
                    raise ApiError("invite_used", "邀请码已被使用", 403)
            if taken is not None:
                raise ApiError("invite_used", "邀请码已被使用", 403)
            if conn.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
                raise ApiError("username_taken", "用户名已存在", 409)
            conn.execute(
                "INSERT INTO users(id,username,display_name,password_hash,role,status,created_at) VALUES(?,?,?,?,?,?,?)",
                (user.id, user.username, user.display_name, password_hash, user.role, user.status, now()),
            )
            if invite_required:
                conn.execute(
                    "UPDATE invites SET used_by=?, used_at=? WHERE code=?", (user.id, now(), _upper(invite))
                )
            return user

    def authenticate(self, username: str, password: str) -> User:
        found = self.by_username(username)
        if found is None or not verify_password(password, found[1]):
            raise ApiError("bad_credentials", "用户名或密码错误", 401)
        user = found[0]
        if user.status != "active":
            raise forbidden("账号已停用")
        with self._db.write() as conn:
            conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (now(), user.id))
        return user

    def change_password(self, user_id: str, current: str, new: str) -> None:
        rows = self._db.query("SELECT password_hash FROM users WHERE id=?", (user_id,))
        if not rows or not verify_password(current, rows[0]["password_hash"]):
            raise ApiError("bad_credentials", "当前密码错误", 401)
        with self._db.write() as conn:
            conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new), user_id))

    def create_invite(self, admin_id: str, note: str = "") -> str:
        code = new_invite_code()
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO invites(code,created_by,created_at,note) VALUES(?,?,?,?)",
                (code, admin_id, now(), note[:200]),
            )
        return code

    def list_invites(self) -> list[dict]:
        rows = self._db.query("SELECT code,created_at,used_by,used_at,note FROM invites ORDER BY created_at DESC LIMIT 200")
        return [dict(r) for r in rows]

    def list_users(self) -> list[dict]:
        rows = self._db.query("SELECT id,username,display_name,role,status,created_at,last_login_at FROM users ORDER BY created_at")
        return [
            {
                "user_id": r["id"],
                "username": r["username"],
                "display_name": r["display_name"],
                "role": r["role"],
                "status": r["status"],
                "created_at": r["created_at"],
                "last_login_at": r["last_login_at"],
            }
            for r in rows
        ]

    def set_status(self, user_id: str, status: str) -> None:
        if status not in {"active", "disabled"}:
            raise ApiError("bad_status", "未知的账号状态", 400)
        with self._db.write() as conn:
            conn.execute("UPDATE users SET status=? WHERE id=?", (status, user_id))

    def generate_recovery_codes(self, user_id: str, count: int = 8) -> list[str]:
        import hashlib
        import secrets

        codes = []
        for _ in range(count):
            raw = secrets.token_hex(8).upper()
            codes.append("CS3-" + "-".join(raw[i:i + 4] for i in range(0, 16, 4)))
        with self._db.write() as conn:
            conn.execute("DELETE FROM recovery_codes WHERE user_id=? AND used_at IS NULL", (user_id,))
            for code in codes:
                conn.execute(
                    "INSERT INTO recovery_codes(user_id,code_hash,created_at) VALUES(?,?,?)",
                    (user_id, hashlib.sha256(code.encode()).hexdigest(), now()),
                )
        return codes

    def recovery_status(self, user_id: str) -> dict:
        rows = self._db.query(
            "SELECT COUNT(*) total, SUM(CASE WHEN used_at IS NULL THEN 1 ELSE 0 END) unused"
            " FROM recovery_codes WHERE user_id=?",
            (user_id,),
        )
        return {"total": int(rows[0]["total"] or 0), "unused": int(rows[0]["unused"] or 0)}

    def use_recovery_code(self, username: str, code: str, new_password: str) -> None:
        import hashlib

        found = self.by_username(username)
        if found is None:
            raise ApiError("bad_credentials", "用户名或恢复码错误", 401)
        user = found[0]
        digest = hashlib.sha256((code or "").strip().upper().encode()).hexdigest()
        row = self._db.query(
            "SELECT id FROM recovery_codes WHERE user_id=? AND code_hash=? AND used_at IS NULL",
            (user.id, digest),
        )
        if not row:
            raise ApiError("bad_recovery_code", "恢复码无效或已使用", 401)
        with self._db.write() as conn:
            conn.execute("UPDATE recovery_codes SET used_at=? WHERE id=?", (now(), row[0]["id"]))
            conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_password), user.id))
        return user

    def ensure_admin(self, username: str, password: str = "") -> str:
        """Create the first administrator. Returns the generated password, or "".

        The password comes from the caller (environment) or is generated once and
        written by the caller to a private file. No default password exists.
        """
        import secrets

        rows = self._db.query("SELECT id FROM users WHERE role='admin' LIMIT 1")
        if rows:
            return ""
        name = _clean_username(username)
        if not name:
            return ""
        generated = ""
        if not password:
            generated = secrets.token_urlsafe(18)
            password = generated
        with self._db.write() as conn:
            existing = conn.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()
            if existing:
                conn.execute("UPDATE users SET role='admin' WHERE id=?", (existing["id"],))
                return ""
            conn.execute(
                "INSERT INTO users(id,username,display_name,password_hash,role,status,created_at) VALUES(?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, name, name, hash_password(password), "admin", "active", now()),
            )
        return generated


def _user(row) -> User:
    return User(row["id"], row["username"], row["display_name"], row["role"], row["status"], row["daily_token_limit"])


def _clean_username(value: str) -> str:
    name = (value or "").strip().lower()
    if not (3 <= len(name) <= 32) or not all(c.isalnum() or c in "._-" for c in name):
        raise ApiError("bad_username", "用户名需为 3-32 位字母、数字或 ._-", 400)
    return name


def _upper(value: str | None) -> str:
    return (value or "").strip().upper()
