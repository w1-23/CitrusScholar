"""Request dependencies: bearer auth, internal token guard, state access."""

from __future__ import annotations

import hmac

from fastapi import Depends, Header, Request

from .errors import forbidden, unauthorized
from .services.users import User, user_from_token
from .state import AppState


def state_of(request: Request) -> AppState:
    return request.app.state.services


def current_user(request: Request, authorization: str = Header(default="")) -> User:
    settings = state_of(request).settings
    if not authorization.lower().startswith("bearer "):
        raise unauthorized()
    return user_from_token(request.app.state.services.db, settings, authorization[7:].strip())


def optional_user(request: Request, authorization: str = Header(default="")) -> User | None:
    try:
        return current_user(request, authorization)
    except Exception:
        return None


def internal_guard(
    request: Request,
    x_web_internal_token: str = Header(default=""),
    authorization: str = Header(default=""),
) -> None:
    """Guard every endpoint the Pi runtime is allowed to call.

    The Pi runtime sends the internal token as ``X-Web-Internal-Token`` for its
    tools, and as ``Authorization: Bearer`` for the OpenAI-compatible model
    provider. Both are accepted, nothing else is.
    """
    state: AppState = request.app.state.services
    expected = state.settings.internal_token
    if not expected:
        raise forbidden("内部令牌未配置")
    supplied = x_web_internal_token
    if not supplied and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise unauthorized("内部调用未授权")


def admin_guard(request: Request, x_admin_token: str = Header(default="")) -> None:
    settings = state_of(request).settings
    if not settings.admin_token or not hmac.compare_digest(x_admin_token, settings.admin_token):
        raise unauthorized("管理员令牌无效")


def admin_user(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise forbidden("需要管理员权限")
    return user
