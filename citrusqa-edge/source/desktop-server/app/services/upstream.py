"""Server-side OpenAI-compatible upstream proxy.

OpenCode Go (`https://opencode.ai/inference/go/openai/v1`) needs a stable
`x-opencode-session` per conversation and a distinct user agent. When the client
sends `x-citrus-session`, it becomes the OpenCode session id; otherwise the
gateway falls back to a deterministic per-user value.

Keys never leave the server: the desktop only ever holds its own JWT.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import AsyncIterator

import httpx

from ..config import Settings
from ..errors import ApiError

_SESSION_HEADER = "x-opencode-session"
_RETRYABLE_STATUS = frozenset({401, 402, 403, 408, 409, 425, 429})


class UpstreamGateway:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._key_cursor = 0
        self._key_lock = threading.Lock()

    def _keys(self) -> tuple[str, ...]:
        configured = self._settings.upstream_keys or (self._settings.upstream_key,)
        return tuple(dict.fromkeys(key for key in configured if key))

    def _ordered_keys(self) -> tuple[str, ...]:
        """Return every key once, rotating the first key for each request."""
        keys = self._keys()
        if not keys:
            raise ApiError(
                "upstream_unconfigured",
                "服务端未配置模型密钥（OPENCODE_API_KEY），模型网关暂不可用",
                503,
            )
        with self._key_lock:
            start = self._key_cursor
            self._key_cursor = (start + 1) % len(keys)
        return tuple(keys[(start + offset) % len(keys)] for offset in range(len(keys)))

    @staticmethod
    def _retryable(status: int) -> bool:
        return status in _RETRYABLE_STATUS or status >= 500

    @staticmethod
    def _response_error(status: int, raw: str, attempts: int, *, bad_gateway: bool = False) -> ApiError:
        return ApiError(
            "upstream_error",
            "模型通道返回错误",
            502 if bad_gateway or status >= 500 else status,
            detail={"status": status, "body": raw[:400], "attempts": attempts},
        )

    # ------------------------------------------------------------------ meta
    def tier(self, tier_id: str):
        for tier in self._settings.model_tiers:
            if tier.tier_id == tier_id:
                return tier
        raise ApiError("model_unknown", f"未知模型档位: {tier_id}", 404)

    def thinking_levels(self, tier_id: str) -> list[str]:
        tier = self.tier(tier_id)
        if (self._settings.upstream_base.rstrip('/') == 'https://opencode.ai/inference/go/openai/v1'
                and tier.upstream_model == 'deepseek-v4.1-flash'):
            return ['off', 'low', 'high', 'xhigh']
        return []

    def catalog(self) -> dict:
        return {
            "default_tier": self._settings.default_tier,
            "models": [{**tier.catalog_entry(), "thinking_levels": self.thinking_levels(tier.tier_id)}
                       for tier in self._settings.model_tiers],
            "upstream": {
                "mode": self._settings.upstream_mode,
                "configured": bool(self._settings.upstream_base and self._keys()),
                "key_count": len(self._keys()),
                "session_header": _SESSION_HEADER,
            },
        }

    def headers(self, session: str = "", request_id: str = "") -> dict:
        keys = self._keys()
        if not self._settings.upstream_base or not keys:
            raise ApiError(
                "upstream_unconfigured",
                "服务端未配置模型密钥（OPENCODE_API_KEY），模型网关暂不可用",
                503,
            )
        return self._headers_for_key(keys[0], session, request_id)

    def _headers_for_key(self, key: str, session: str = "", request_id: str = "") -> dict:
        session_id = session or self._settings.upstream_session or f"citrus-{uuid.uuid4().hex[:16]}"
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": self._settings.user_agent,
            _SESSION_HEADER: session_id,
            "x-request-id": request_id or f"req_{uuid.uuid4().hex[:12]}",
        }

    def _payload(self, tier_id: str, body: dict) -> tuple[dict, dict]:
        tier = self.tier(tier_id)
        payload = dict(body)
        payload.pop("model", None)
        if not self.thinking_levels(tier_id):
            payload.pop("thinking", None)
            payload.pop("reasoning_effort", None)
        payload["model"] = tier.upstream_model
        payload.setdefault("stream", False)
        if payload.get("max_tokens") is None:
            payload.pop("max_tokens", None)
        return tier, payload

    # --------------------------------------------------------------- request
    async def complete(self, tier_id: str, body: dict, *, session: str = "") -> AsyncIterator[bytes]:
        _, payload = self._payload(tier_id, body)
        keys = self._ordered_keys()
        session_id = session or self._settings.upstream_session or f"citrus-{uuid.uuid4().hex[:16]}"
        request_id = f"req_{uuid.uuid4().hex[:12]}"
        timeout = httpx.Timeout(self._settings.request_timeout, connect=20.0)
        for attempt, key in enumerate(keys, 1):
            headers = self._headers_for_key(key, session_id, request_id)
            headers["Accept"] = "text/event-stream" if payload.get("stream") else "application/json"
            started = False
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    async with client.stream(
                        "POST", f"{self._settings.upstream_base}/chat/completions", json=payload, headers=headers
                    ) as response:
                        if response.status_code >= 400:
                            raw = await response.aread()
                            if attempt < len(keys) and self._retryable(response.status_code):
                                continue
                            raise self._response_error(response.status_code, raw.decode("utf-8", "replace"), attempt)
                        # aiter_bytes decodes Content-Encoding; aiter_raw would leak gzip into SSE.
                        async for chunk in response.aiter_bytes():
                            started = True
                            yield chunk
                        return
            except ApiError:
                raise
            except httpx.RequestError as exc:
                # Never replay a stream that may already have emitted bytes to the client.
                if attempt < len(keys) and not started:
                    continue
                raise ApiError(
                    "upstream_error", "模型通道暂时不可用", 502,
                    detail={"error": type(exc).__name__, "attempts": attempt, "partial": started},
                ) from exc

    async def complete_json(self, tier_id: str, body: dict, *, session: str = "") -> dict:
        _, payload = self._payload(tier_id, body)
        payload["stream"] = False
        keys = self._ordered_keys()
        session_id = session or self._settings.upstream_session or f"citrus-{uuid.uuid4().hex[:16]}"
        request_id = f"req_{uuid.uuid4().hex[:12]}"
        timeout = httpx.Timeout(self._settings.request_timeout, connect=20.0)
        for attempt, key in enumerate(keys, 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        f"{self._settings.upstream_base}/chat/completions", json=payload,
                        headers=self._headers_for_key(key, session_id, request_id),
                    )
                if response.status_code >= 400:
                    if attempt < len(keys) and self._retryable(response.status_code):
                        continue
                    raise self._response_error(response.status_code, response.text, attempt, bad_gateway=True)
                return response.json()
            except ApiError:
                raise
            except httpx.RequestError as exc:
                if attempt < len(keys):
                    continue
                raise ApiError(
                    "upstream_error", "模型通道暂时不可用", 502,
                    detail={"error": type(exc).__name__, "attempts": attempt},
                ) from exc
        raise ApiError("upstream_error", "模型通道暂不可用", 502)

    async def probe(self, tier_id: str, session: str = "citrus-probe") -> dict:
        """Round-trip check used by the admin console and acceptance."""
        data = await self.complete_json(
            tier_id,
            {"messages": [{"role": "user", "content": "Reply with exactly: OK"}], "max_tokens": 256},
            session=session,
        )
        return {
            "model": data.get("model"),
            "content": ((data.get("choices") or [{}])[0].get("message") or {}).get("content", ""),
            "usage": data.get("usage"),
        }


def extract_usage(payload: bytes) -> dict | None:
    """Read usage from a buffered JSON body or the last SSE frame."""
    text = payload.decode("utf-8", "replace").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            return json.loads(text).get("usage")
        except ValueError:
            return None
    usage = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            frame = json.loads(data)
        except ValueError:
            continue
        if frame.get("usage"):
            usage = frame["usage"]
    return usage
