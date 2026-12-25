"""API error type shared by every web module."""

from __future__ import annotations


class ApiError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = detail or {}

    def payload(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "detail": self.detail}}


def unauthorized(message: str = "请先登录") -> ApiError:
    return ApiError("unauthorized", message, 401)


def forbidden(message: str = "没有权限") -> ApiError:
    return ApiError("forbidden", message, 403)


def not_found(message: str = "资源不存在") -> ApiError:
    return ApiError("not_found", message, 404)


def rate_limited(message: str = "请求过于频繁，请稍后再试") -> ApiError:
    return ApiError("rate_limited", message, 429)


def unavailable(message: str, code: str = "service_unavailable", detail: dict | None = None) -> ApiError:
    return ApiError(code, message, 503, detail)
