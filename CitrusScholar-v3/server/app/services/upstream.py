"""Server-side OpenAI-compatible upstream proxy.

OpenCode Go (`https://opencode.ai/inference/go/openai/v1`) needs a stable
`x-opencode-session` per conversation and a distinct user agent. When the client
sends `x-citrus-session`, it becomes the OpenCode session id; otherwise the
gateway falls back to a deterministic per-user value.

Keys never leave the server: the desktop only ever holds its own JWT.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

import httpx

from ..config import Settings
from ..errors import ApiError

_SESSION_HEADER = "x-opencode-session"


class UpstreamGateway:
    def __init__(self, settings: Settings):
        self._settings = settings

    # ------------------------------------------------------------------ meta
    def tier(self, tier_id: str):
        for tier in self._settings.model_tiers:
            if tier.tier_id == tier_id:
                return tier
        raise ApiError("model_unknown", f"未知模型档位: {tier_id}", 404)

    def catalog(self) -> dict:
        return {
            "default_tier": self._settings.default_tier,
            "models": [tier.catalog_entry() for tier in self._settings.model_tiers],
            "upstream": {
                "mode": self._settings.upstream_mode,
                "configured": bool(self._settings.upstream_base and self._settings.upstream_key),
                "session_header": _SESSION_HEADER,
            },
        }

    def headers(self, session: str = "", request_id: str = "") -> dict:
        if not self._settings.upstream_base or not self._settings.upstream_key:
            raise ApiError(
                "upstream_unconfigured",
                "服务端未配置模型密钥（OPENCODE_API_KEY），模型网关暂不可用",
                503,
            )
        session_id = session or self._settings.upstream_session or f"citrus-{uuid.uuid4().hex[:16]}"
        return {
            "Authorization": f"Bearer {self._settings.upstream_key}",
            "Content-Type": "application/json",
            "User-Agent": self._settings.user_agent,
            _SESSION_HEADER: session_id,
            "x-request-id": request_id or f"req_{uuid.uuid4().hex[:12]}",
        }

    def _payload(self, tier_id: str, body: dict) -> tuple[dict, dict]:
        tier = self.tier(tier_id)
        payload = dict(body)
        payload.pop("model", None)
        payload["model"] = tier.upstream_model
        payload.setdefault("stream", False)
        if payload.get("max_tokens") is None:
            payload.pop("max_tokens", None)
        return tier, payload

    # --------------------------------------------------------------- request
    async def complete(self, tier_id: str, body: dict, *, session: str = "") -> AsyncIterator[bytes]:
        _, payload = self._payload(tier_id, body)
        headers = self.headers(session)
        headers["Accept"] = "text/event-stream" if payload.get("stream") else "application/json"
        timeout = httpx.Timeout(self._settings.request_timeout, connect=20.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream(
                "POST", f"{self._settings.upstream_base}/chat/completions", json=payload, headers=headers
            ) as response:
                if response.status_code >= 400:
                    raw = await response.aread()
                    raise ApiError(
                        "upstream_error",
                        "模型通道返回错误",
                        502 if response.status_code >= 500 else response.status_code,
                        detail={"status": response.status_code, "body": raw.decode("utf-8", "replace")[:400]},
                    )
                # aiter_bytes decodes Content-Encoding; aiter_raw would leak gzip into SSE.
                async for chunk in response.aiter_bytes():
                    yield chunk

    async def complete_json(self, tier_id: str, body: dict, *, session: str = "") -> dict:
        _, payload = self._payload(tier_id, body)
        payload["stream"] = False
        timeout = httpx.Timeout(self._settings.request_timeout, connect=20.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{self._settings.upstream_base}/chat/completions", json=payload, headers=self.headers(session)
            )
        if response.status_code >= 400:
            raise ApiError(
                "upstream_error",
                "模型通道返回错误",
                502,
                detail={"status": response.status_code, "body": response.text[:300]},
            )
        return response.json()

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
