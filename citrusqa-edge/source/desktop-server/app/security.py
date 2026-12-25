"""Password hashing and signed bearer tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

from .errors import unauthorized

_SCRYPT = dict(n=2**14, r=8, p=1)


def hash_password(password: str) -> str:
    _validate_password(password)
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=32, **_SCRYPT)
    return "scrypt${}${}${}".format(
        base64.urlsafe_b64encode(salt).decode().rstrip("="),
        base64.urlsafe_b64encode(digest).decode().rstrip("="),
        "",
    ).rstrip("$")


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = _b64d(salt_b64)
        expected = _b64d(digest_b64)
        candidate = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=len(expected), **_SCRYPT)
        return hmac.compare_digest(candidate, expected)
    except (ValueError, TypeError):
        return False


def _validate_password(password: str) -> None:
    if not isinstance(password, str) or len(password) < 8:
        from .errors import ApiError

        raise ApiError("weak_password", "密码至少 8 位", 400)


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue_token(secret: str, user_id: str, role: str, ttl: int, session_version: int = 0) -> tuple[str, int]:
    exp = int(time.time()) + ttl
    header = _b64e(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64e(
        json.dumps({"sub": user_id, "role": role, "sv": session_version, "exp": exp, "iat": int(time.time())}, separators=(",", ":")).encode()
    )
    signing = f"{header}.{payload}".encode()
    signature = _b64e(hmac.new(secret.encode(), signing, hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}", exp


def verify_token(secret: str, token: str) -> dict:
    try:
        header, payload, signature = token.split(".")
        signing = f"{header}.{payload}".encode()
        expected = _b64e(hmac.new(secret.encode(), signing, hashlib.sha256).digest())
        if not hmac.compare_digest(expected, signature):
            raise unauthorized("登录凭证无效")
        claims = json.loads(_b64d(payload))
        if int(claims.get("exp", 0)) < time.time():
            raise unauthorized("登录已过期，请重新登录")
        return claims
    except (ValueError, json.JSONDecodeError):
        raise unauthorized("登录凭证无效")


def new_invite_code() -> str:
    return "CS3-" + secrets.token_hex(6).upper()
