"""Account persistence. Routes never touch SQL directly."""

from __future__ import annotations

import re
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Callable

from .invitations import attach_ledger, redeem
from ..db import Database, now
from ..errors import ApiError, forbidden
from ..security import hash_password, new_invite_code, verify_password

from .reset_codes import consume_reset_code, issue_reset_code
from .sms_recovery import SignupProof, invalid_code


_USER_SELECT = (
    "SELECT users.*, COALESCE(s.version, 0) AS session_version FROM users "
    "LEFT JOIN account_session_versions s ON s.account_id = users.id "
)


@dataclass(frozen=True, slots=True)
class User:
    id: str
    username: str
    display_name: str
    role: str
    status: str
    daily_token_limit: int
    session_version: int = 0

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
        rows = self._db.query(_USER_SELECT + "WHERE users.id=?", (user_id,))
        return _user(rows[0]) if rows else None

    def by_username(self, username: str) -> tuple[User, str] | None:
        rows = self._db.query(_USER_SELECT + "WHERE users.username=?", (username.strip().lower(),))
        return (_user(rows[0]), rows[0]["password_hash"]) if rows else None

    def register(self, username: str, password: str, invite: str | None, invite_required: bool) -> User:
        user = _new_user(username)
        password_hash = hash_password(password)
        with self._db.write() as conn:
            shared = bool(self._db.invitation_ledger)
            if shared:
                attach_ledger(conn, self._db.invitation_ledger)
                conn.execute("BEGIN IMMEDIATE")
                if not redeem(conn, invite or "", "desktop", user.id, now(), attached=True):
                    raise ApiError("invite_invalid", "邀请码无效或本端名额已用", 403)
            else:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT used_by FROM invites WHERE code=?", (_upper(invite),)).fetchone()
                if invite_required and row is None:
                    raise ApiError("invite_invalid", "邀请码无效", 403)
                if row is not None and row["used_by"] is not None:
                    raise ApiError("invite_used", "邀请码已被使用", 403)
            _insert_user(conn, user, password_hash)
            if invite_required and not shared:
                conn.execute(
                    "UPDATE invites SET used_by=?, used_at=? WHERE code=?", (user.id, now(), _upper(invite))
                )
            return user

    def register_by_phone(self, username: str, password: str, phone: str | None, *,
                          verify_phone: Callable[[str], SignupProof] | None = None) -> User:
        if not phone or not phone.strip():
            raise ApiError("phone_required", "请输入手机号", 400)
        normalized = _normalize_phone(phone)
        if verify_phone is None:
            raise invalid_code()
        user = _new_user(username)
        proof = verify_phone(normalized)
        password_hash = hash_password(password)
        with self._db.write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            proof.consume(conn)
            _insert_user(conn, user, password_hash)
            inserted = conn.execute(
                "INSERT INTO account_phones(account_id,phone) VALUES(?,?) ON CONFLICT(phone) DO NOTHING",
                (user.id, normalized),
            ).rowcount
            if not inserted:
                raise ApiError("phone_taken", "该手机号已注册", 409)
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
        if self._db.invitation_ledger:
            raise ApiError("administrator_reset_required", "请联系管理员获取重置码", 403)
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
        if self._db.invitation_ledger:
            return {"total": 0, "unused": 0}
        rows = self._db.query(
            "SELECT COUNT(*) total, SUM(CASE WHEN used_at IS NULL THEN 1 ELSE 0 END) unused"
            " FROM recovery_codes WHERE user_id=?",
            (user_id,),
        )
        return {"total": int(rows[0]["total"] or 0), "unused": int(rows[0]["unused"] or 0)}

    def issue_administrator_reset(self, user_id: str, admin_id: str) -> str:
        with self._db.write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target = conn.execute("SELECT 1 FROM users WHERE id=? AND role='user' AND status='active'", (user_id,)).fetchone()
            if target is None:
                raise ApiError("account_unavailable", "账号不可用", 404)
            return issue_reset_code(conn, user_id, admin_id, now())

    def use_recovery_code(self, username: str, code: str, replacement: str) -> User:
        import hashlib

        found = self.by_username(username)
        if found is None or found[0].status != "active":
            raise ApiError("bad_recovery_code", "用户名或重置码无效", 401)
        user = found[0]
        code = code.strip()
        replacement_hash = hash_password(replacement)
        with self._db.write() as conn:
            conn.execute("BEGIN IMMEDIATE")
            invalid = ApiError("bad_recovery_code", "用户名或重置码无效", 401)
            active = conn.execute("SELECT 1 FROM users WHERE id=? AND status='active'", (user.id,)).fetchone()
            if active is None:
                raise invalid
            at = now()
            if code.startswith("RESET-"):
                consumed = consume_reset_code(conn, user.id, code, at)
            elif self._db.invitation_ledger:
                raise invalid
            else:
                digest = hashlib.sha256(code.upper().encode()).hexdigest()
                consumed = conn.execute(
                    "UPDATE recovery_codes SET used_at=? WHERE user_id=? AND code_hash=? AND used_at IS NULL",
                    (at, user.id, digest),
                ).rowcount == 1
            if not consumed:
                raise invalid
            conn.execute("UPDATE users SET password_hash=? WHERE id=? AND status='active'", (replacement_hash, user.id))
            conn.execute("UPDATE administrator_reset_codes SET used_at=? WHERE account_id=? AND used_at IS NULL", (at, user.id))
            conn.execute("UPDATE recovery_codes SET used_at=? WHERE user_id=? AND used_at IS NULL", (at, user.id))
            conn.execute(
                "INSERT INTO account_session_versions(account_id,version) VALUES (?,1) "
                "ON CONFLICT(account_id) DO UPDATE SET version=version+1", (user.id,),
            )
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


def _new_user(username: str) -> User:
    name = _clean_username(username)
    return User(uuid.uuid4().hex, name, name, "user", "active", 0)


def _insert_user(conn: sqlite3.Connection, user: User, password_hash: str) -> None:
    inserted = conn.execute(
        "INSERT INTO users(id,username,display_name,password_hash,role,status,created_at) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(username) DO NOTHING",
        (user.id, user.username, user.display_name, password_hash, user.role, user.status, now()),
    ).rowcount
    if not inserted:
        raise ApiError("username_taken", "用户名已存在", 409)


def _normalize_phone(phone: str) -> str:
    compact = re.sub(r"[\s()\-]", "", phone)
    match = re.fullmatch(r"(?:\+86|0086|86)?(1[3-9][0-9]{9})", compact)
    if not match:
        raise ApiError("invalid_phone", "请输入有效的中国大陆 11 位手机号", 400)
    return f"+86{match[1]}"


def _user(row) -> User:
    return User(row["id"], row["username"], row["display_name"], row["role"], row["status"], row["daily_token_limit"], row["session_version"])


def _clean_username(value: str) -> str:
    name = (value or "").strip().lower()
    if not (3 <= len(name) <= 32) or not all(c.isalnum() or c in "._-" for c in name):
        raise ApiError("bad_username", "用户名需为 3-32 位字母、数字或 ._-", 400)
    return name


def _upper(value: str | None) -> str:
    return (value or "").strip().upper()
