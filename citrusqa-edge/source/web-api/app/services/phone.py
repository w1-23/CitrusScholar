"""Normalize mainland China mobile numbers for Web signup."""

from __future__ import annotations

import re

from ..errors import ApiError

_SEPARATORS = re.compile(r"[\s()\-]+")
_MOBILE = re.compile(r"(?:\+86|0086|86)?(1[3-9][0-9]{9})")


def normalize_mobile(phone: str) -> str:
    if not phone.strip():
        raise ApiError("phone_required", "请输入手机号码", 400)
    match = _MOBILE.fullmatch(_SEPARATORS.sub("", phone))
    if not match:
        raise ApiError("invalid_phone", "请输入有效的中国大陆 11 位手机号码", 400)
    return "+86" + match[1]
