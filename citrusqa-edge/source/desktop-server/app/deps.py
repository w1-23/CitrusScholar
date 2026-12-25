"""Request dependencies: bearer auth and role guards."""

from __future__ import annotations

from fastapi import Depends, Header, Request

from .errors import forbidden, unauthorized
from .security import verify_token
from .services.users import User
from .state import AppState


def state_of(request: Request) -> AppState:
    return request.app.state.services


def current_user(request: Request, authorization: str = Header(default="")) -> User:
    state: AppState = request.app.state.services
    if not authorization.lower().startswith("bearer "):
        raise unauthorized()
    claims = verify_token(state.settings.jwt_secret, authorization[7:].strip())
    user = state.users.by_id(str(claims.get("sub", "")))
    if user is None or user.status != "active" or claims.get("sv", 0) != user.session_version:
        raise unauthorized("账号不可用")
    return user


def admin_user(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise forbidden("需要管理员权限")
    return user


def optional_user(request: Request, authorization: str = Header(default="")) -> User | None:
    try:
        return current_user(request, authorization)
    except Exception:
        return None
