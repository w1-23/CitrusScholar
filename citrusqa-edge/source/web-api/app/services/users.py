"""Independent Web accounts, registration, login, profile, and admin controls."""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable

from ..config import Settings
from .invitations import attach_ledger, redeem
from ..db import Database, now
from ..errors import ApiError, forbidden, unauthorized
from ..security import hash_password, new_id, verify_password
from .invites import consume_invite
from .phone import normalize_mobile
from .sms_recovery import SignupProof, invalid_code

_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_USERNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{2,31}$")


@dataclass(frozen=True, slots=True)
class User:
    id: str
    email: str
    display_name: str
    role: str
    status: str
    token_version: int
    created_at: int
    username: str | None = None

    def public(self) -> dict:
        return {
            "id": self.id,
            "email": "" if self.email.startswith(("invite:", "phone:")) else self.email,
            "username": self.username or "",
            "display_name": self.display_name,
            "role": self.role,
            "created_at": self.created_at,
        }

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class UserService:
    def __init__(self, database: Database, settings: Settings):
        self.db = database
        self.settings = settings

    # ------------------------------------------------------------- helpers
    @staticmethod
    def normalize_email(email: str) -> str:
        value = (email or "").strip().lower()
        if not _EMAIL.match(value) or len(value) > 190:
            raise ApiError("invalid_email", "请输入有效的邮箱地址", 400)
        return value

    @staticmethod
    def normalize_username(username: str) -> str:
        value = (username or "").strip()
        if not value:
            return ""
        if not _USERNAME.match(value):
            raise ApiError("invalid_username", "用户名需 3–32 位字母、数字或 . _ -", 400)
        return value

    def _row_to_user(self, row: sqlite3.Row | None) -> User | None:
        if row is None:
            return None
        return User(
            id=row["id"],
            email=row["email"],
            display_name=row["display_name"],
            role=row["role"],
            status=row["status"],
            token_version=row["token_version"],
            created_at=row["created_at"],
            username=row["username"] if "username" in row.keys() else None,
        )

    def by_id(self, user_id: str) -> User | None:
        return self._row_to_user(self.db.fetch_one("SELECT * FROM users WHERE id = ?", (user_id,)))

    def by_email(self, email: str) -> User | None:
        return self._row_to_user(self.db.fetch_one("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)))

    def by_identifier(self, identifier: str) -> User | None:
        value = (identifier or "").strip()
        if not value or value.lower().startswith(("invite:", "phone:")):
            return None
        user = self.by_email(value)
        if user is not None:
            return user
        return self._row_to_user(self.db.fetch_one("SELECT * FROM users WHERE lower(username) = ?", (value.lower(),)))

    # ---------------------------------------------------------- registration
    def register(
        self,
        email: str,
        password: str,
        *,
        invite: str = "",
        code: str = "",
        display_name: str = "",
        username: str = "",
        phone: str = "",
        verify_phone: Callable[[str], SignupProof] | None = None,
    ) -> User:
        handle = self.normalize_username(username)
        user_id = new_id("usr_")
        mode = self.settings.registration_mode
        normalized_phone = None
        if mode == "phone":
            normalized_phone = normalize_mobile(phone)
            if not handle:
                raise ApiError("invalid_username", "请输入用户名", 400)
            address = f"phone:{user_id}"
        elif not email.strip() and mode == "invite":
            if not handle:
                raise ApiError("invalid_username", "请输入用户名", 400)
            address = f"invite:{user_id}"
        else:
            address = self.normalize_email(email)
        if mode == "email":
            self._check_code(address, code, purpose="register")
        if self.by_email(address) is not None:
            raise ApiError("email_taken", "该邮箱已注册，请直接登录", 409)
        if handle and self._row_to_user(
            self.db.fetch_one("SELECT * FROM users WHERE lower(username) = ?", (handle.lower(),))
        ):
            raise ApiError("username_taken", "用户名已被占用", 409)

        proof = None
        if normalized_phone is not None:
            if verify_phone is None:
                raise invalid_code()
            if len(password) < self.settings.password_min_length:
                raise ApiError("weak_password", f"密码至少 {self.settings.password_min_length} 位", 400)
            proof = verify_phone(normalized_phone)
        password_hash = hash_password(password, min_length=self.settings.password_min_length)
        with self.db.connect() as connection:
            shared_invite = self.db.invitation_ledger and mode == "invite"
            if shared_invite:
                attach_ledger(connection, self.db.invitation_ledger)
            connection.execute("BEGIN IMMEDIATE")
            if mode == "phone":
                if proof is None:
                    raise invalid_code()
                proof.consume(connection)
                invite_reference = ""
            elif shared_invite:
                if not redeem(connection, invite, "web", user_id, now(), attached=True):
                    raise ApiError("invite_invalid", "邀请码无效或本端名额已用", 403)
                invite_reference = "shared"
            else:
                invite_reference = consume_invite(connection, invite).code
            if handle and connection.execute(
                "SELECT 1 FROM users WHERE lower(username) = ?", (handle.lower(),)
            ).fetchone():
                raise ApiError("username_taken", "用户名已被占用", 409)
            try:
                connection.execute(
                    "INSERT INTO users (id, email, password_hash, display_name, role, status, token_version,"
                    " created_at, username, invite_code, phone) VALUES (?, ?, ?, ?, 'user', 'active', 1, ?, ?, ?, ?)",
                    (
                        user_id,
                        address,
                        password_hash,
                        display_name.strip()[:40] or handle or address.split("@")[0][:40],
                        now(),
                        handle or None,
                        invite_reference,
                        normalized_phone,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                message = str(exc)
                if "users.phone" in message:
                    raise ApiError("phone_taken", "该手机号码已注册，请使用用户名登录", 409) from exc
                if "username" in message:
                    raise ApiError("username_taken", "用户名已被占用", 409)
                raise ApiError("email_taken", "该邮箱已注册，请直接登录", 409)
        user = self.by_id(user_id)
        assert user is not None
        return user

    # --------------------------------------------------------------- sign in
    def authenticate(self, identifier: str, password: str) -> User:
        user = self.by_identifier(identifier)
        if user is None or not verify_password(password, self._hash_of(user.id)):
            raise ApiError("bad_credentials", "账号或密码不正确", 401)
        if user.status != "active":
            raise forbidden(self._disabled_message(user.id))
        self.db.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now(), user.id))
        return user

    def _hash_of(self, user_id: str) -> str:
        row = self.db.fetch_one("SELECT password_hash FROM users WHERE id = ?", (user_id,))
        return row["password_hash"] if row else ""

    def _disabled_message(self, user_id: str) -> str:
        row = self.db.fetch_one("SELECT disabled_reason FROM users WHERE id = ?", (user_id,))
        reason = (row["disabled_reason"] if row else "") or ""
        return f"账号已被停用{('：' + reason) if reason else '，请联系管理员'}"

    def change_password(self, user: User, current: str, new: str) -> None:
        if not verify_password(current, self._hash_of(user.id)):
            raise ApiError("bad_credentials", "当前密码不正确", 400)
        password_hash = hash_password(new, min_length=self.settings.password_min_length)
        self.db.execute(
            "UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE id = ?",
            (password_hash, user.id),
        )

    def issue_administrator_reset(self, user_id: str, admin_id: str) -> str:
        from .reset_codes import issue_reset_code

        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target = conn.execute(
                "SELECT 1 FROM users WHERE id=? AND role='user' AND status='active'", (user_id,),
            ).fetchone()
            if target is None:
                raise ApiError("account_unavailable", "账号不可用", 404)
            return issue_reset_code(conn, user_id, admin_id, now())

    def use_administrator_reset(self, username: str, code: str, replacement: str) -> str:
        from .reset_codes import consume_reset_code

        invalid = ApiError("bad_recovery_code", "用户名或重置码无效", 401)
        account = self.by_identifier(username)
        if account is None or account.role != "user" or account.status != "active":
            raise invalid
        replacement_hash = hash_password(replacement, min_length=self.settings.password_min_length)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not consume_reset_code(conn, account.id, code.strip(), now()):
                raise invalid
            updated = conn.execute(
                "UPDATE users SET password_hash=?, token_version=token_version+1 "
                "WHERE id=? AND role='user' AND status='active'", (replacement_hash, account.id),
            )
            if updated.rowcount != 1:
                raise invalid
        return account.id

    # ------------------------------------------------------------ email codes
    def request_code(self, email: str, purpose: str = "register") -> str:
        address = self.normalize_email(email)
        if purpose == "register" and self.by_email(address) is not None:
            raise ApiError("email_taken", "该邮箱已注册，请直接登录", 409)
        return self._issue_code(address, purpose)

    def _issue_code(self, email: str, purpose: str) -> str:
        from ..security import hash_code, new_code

        recent = self.db.fetch_one(
            "SELECT created_at FROM email_codes WHERE email = ? AND purpose = ? ORDER BY created_at DESC LIMIT 1",
            (email, purpose),
        )
        if recent and now() - recent["created_at"] < 60:
            raise ApiError("too_many_codes", "验证码发送过于频繁，请稍后再试", 429)
        code = new_code()
        self.db.execute(
            "INSERT INTO email_codes (id, email, purpose, code_hash, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (new_id("code_"), email, purpose, hash_code(code), now() + 600, now()),
        )
        return code

    def _check_code(self, email: str, code: str, *, purpose: str) -> None:
        from ..security import verify_code

        row = self.db.fetch_one(
            "SELECT * FROM email_codes WHERE email = ? AND purpose = ? AND used_at IS NULL"
            " ORDER BY created_at DESC LIMIT 1",
            (email, purpose),
        )
        if row is None or row["expires_at"] < now():
            raise ApiError("code_expired", "验证码已过期，请重新获取", 400)
        if row["attempts"] >= 5:
            raise ApiError("code_locked", "验证码错误次数过多，请重新获取", 429)
        if not verify_code(code, row["code_hash"]):
            self.db.execute("UPDATE email_codes SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
            raise ApiError("bad_code", "验证码不正确", 400)
        self.db.execute("UPDATE email_codes SET used_at = ? WHERE id = ?", (now(), row["id"]))

    # --------------------------------------------------------------- admin
    def set_status(self, user_id: str, status: str, *, reason: str = "", actor: str = "") -> None:
        if status not in {"active", "disabled"}:
            raise ApiError("bad_status", "状态不合法", 400)
        row = self.db.fetch_one("SELECT role FROM users WHERE id = ?", (user_id,))
        if row is None:
            raise ApiError("user_missing", "账号不存在", 404)
        if row["role"] == "admin" and status == "disabled":
            raise ApiError("cannot_disable_admin", "不能停用管理员账号", 400)
        self.db.execute(
            "UPDATE users SET status = ?, disabled_reason = ?, disabled_at = ?, disabled_by = ?,"
            " token_version = token_version + 1 WHERE id = ?",
            (status, reason[:120] if status == "disabled" else "", now() if status == "disabled" else None, actor[:64], user_id),
        )

    def ensure_admin(self, username: str, password: str, *, email: str = "") -> User | None:
        """Create the bootstrap administrator when none exists."""
        handle = self.normalize_username(username)
        existing = self.db.fetch_one("SELECT * FROM users WHERE role = 'admin' LIMIT 1")
        if existing is not None:
            return None
        address = (email or f"{handle.lower()}@local").lower()
        password_hash = hash_password(password, min_length=self.settings.password_min_length)
        user_id = new_id("usr_")
        self.db.execute(
            "INSERT INTO users (id, email, password_hash, display_name, role, status, token_version, created_at, username)"
            " VALUES (?, ?, ?, ?, 'admin', 'active', 1, ?, ?)",
            (user_id, address, password_hash, handle, now(), handle),
        )
        return self.by_id(user_id)

    def list_users(self, *, query: str = "", limit: int = 100, offset: int = 0) -> tuple[list[dict], int]:
        where = ""
        params: tuple = ()
        if query:
            where = "WHERE email LIKE ? OR lower(username) LIKE ? OR display_name LIKE ?"
            like = f"%{query.strip().lower()}%"
            params = (like, like, like)
        total_row = self.db.fetch_one(f"SELECT COUNT(*) AS total FROM users {where}", params)
        rows = self.db.fetch_all(
            f"SELECT * FROM users {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(limit, 200)), max(0, offset)),
        )
        return [self._admin_row(row) for row in rows], int(total_row["total"] or 0) if total_row else 0

    def _admin_row(self, row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "email": "" if row["email"].startswith("phone:") else row["email"],
            "username": row["username"] or "",
            "display_name": row["display_name"],
            "role": row["role"],
            "status": row["status"],
            "created_at": row["created_at"],
            "last_login_at": row["last_login_at"],
            "invite_code": row["invite_code"] or "",
            "disabled_reason": row["disabled_reason"] or "",
        }

    def stats(self) -> dict:
        row = self.db.fetch_one(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS active,"
            " SUM(CASE WHEN role='admin' THEN 1 ELSE 0 END) AS admins FROM users"
        )
        today = int(time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1)))
        fresh = self.db.fetch_one("SELECT COUNT(*) AS total FROM users WHERE created_at >= ?", (today,))
        return {
            "total": int(row["total"] or 0) if row else 0,
            "active": int(row["active"] or 0) if row else 0,
            "disabled": int((row["total"] or 0) - (row["active"] or 0)) if row else 0,
            "admins": int(row["admins"] or 0) if row else 0,
            "registered_today": int(fresh["total"] or 0) if fresh else 0,
        }


def user_from_token(database: Database, settings: Settings, token: str) -> User:
    from ..security import verify_token

    claims = verify_token(settings.jwt_secret, token)
    row = database.fetch_one("SELECT * FROM users WHERE id = ?", (str(claims.get("sub", "")),))
    if row is None:
        raise unauthorized()
    if row["status"] != "active":
        raise unauthorized("账号不可用")
    if int(claims.get("ver", 0)) != int(row["token_version"]):
        raise unauthorized("登录状态已失效，请重新登录")
    return User(
        id=row["id"],
        email=row["email"],
        display_name=row["display_name"],
        role=row["role"],
        status=row["status"],
        token_version=row["token_version"],
        created_at=row["created_at"],
        username=row["username"] if "username" in row.keys() else None,
    )
