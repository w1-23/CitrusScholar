"""Uniform error envelope shared by every gateway route."""

from __future__ import annotations

from fastapi import HTTPException


class ApiError(HTTPException):
    def __init__(self, code: str, message: str, status_code: int = 400, *, detail: dict | None = None):
        super().__init__(
            status_code=status_code,
            detail={"error": {"code": code, "message": message, "detail": detail or {}}},
        )
        self.code = code


def unauthorized(message: str = "需要登录") -> ApiError:
    return ApiError("unauthenticated", message, 401)


def forbidden(message: str = "没有访问权限") -> ApiError:
    return ApiError("forbidden", message, 403)
