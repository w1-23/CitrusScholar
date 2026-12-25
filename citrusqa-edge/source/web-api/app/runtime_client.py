"""Client for the Pi问答 runtime (Node + Pi SDK).

The runtime listens on loopback only and authenticates with the internal token.
It streams newline-delimited SSE frames; this module parses them into
``(event, payload)`` pairs so the API can forward and persist them.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx

from .config import Settings
from .errors import ApiError, unavailable


class RuntimeClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.base = settings.runtime_base.rstrip("/")
        self.token = settings.runtime_token

    @property
    def headers(self) -> dict:
        return {"X-Web-Internal-Token": self.token, "Content-Type": "application/json"}

    async def health(self) -> dict:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base}/health", headers=self.headers)
            if response.status_code != 200:
                return {"status": "error", "code": response.status_code}
            return response.json()
        except Exception as exc:  # noqa: BLE001 - health must never raise
            return {"status": "unreachable", "reason": str(exc)[:160]}

    async def ask(
        self,
        conversation_id: str,
        *,
        user_id: str,
        text: str,
        images: list[dict] | None = None,
        context_idle: bool = False,
        submission_id: str = "",
        resume: bool = False,
        thinking_level: str | None = None,
        web_enabled: bool = True,
        model_tier: str | None = None,
        research_tools: list[str] | None = None,
        clarification_enabled: bool = False,
    ) -> AsyncIterator[tuple[str, dict]]:
        payload = {
            "conversation_id": conversation_id,
            "user_id": user_id,
            "text": text,
            "images": images or [],
            "context_idle": context_idle,
            "submission_id": submission_id,
            "resume": resume,
        }
        if clarification_enabled:
            payload["clarification_enabled"] = True
        if research_tools is not None:
            payload["research_tools"] = research_tools
        if not resume:
            payload["web_enabled"] = web_enabled
            if model_tier is not None:
                payload["model_tier"] = model_tier
        if thinking_level is not None:
            payload["thinking_level"] = thinking_level
        url = f"{self.base}/v1/sessions/{conversation_id}/ask"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.settings.runtime_timeout, connect=10.0)) as client:
                async with client.stream("POST", url, json=payload, headers=self.headers) as response:
                    if response.status_code != 200:
                        body = (await response.aread()).decode("utf-8", "replace")[:400]
                        raise unavailable("问答服务暂时不可用", "runtime_error", {"status": response.status_code, "body": body})
                    async for event, data in _iter_sse(response):
                        yield event, data
        except httpx.HTTPError as exc:
            raise unavailable("问答服务连接中断", "runtime_unreachable", {"reason": str(exc)[:160]})

    async def clarify(self, conversation_id: str, user_id: str, prompt_id: str, answer: str) -> None:
        url = f"{self.base}/v1/sessions/{conversation_id}/clarify"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.post(url, headers=self.headers, json={
                    "user_id": user_id, "id": prompt_id, "answer": answer,
                })
        except httpx.HTTPError:
            raise unavailable("无法提交澄清回复", "runtime_unreachable") from None
        if response.status_code == 409:
            raise ApiError("clarification_closed", "此轮澄清已结束", 409)
        if response.status_code != 200:
            raise unavailable("无法提交澄清回复", "runtime_error")

    async def abort(self, conversation_id: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(f"{self.base}/v1/sessions/{conversation_id}/abort", headers=self.headers)
        except httpx.HTTPError:
            pass

    async def delete(self, conversation_id: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.delete(f"{self.base}/v1/sessions/{conversation_id}", headers=self.headers)
        except httpx.HTTPError:
            pass

    async def shutdown(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(f"{self.base}/v1/shutdown", headers=self.headers)
        except httpx.HTTPError:
            pass


async def _iter_sse(response: httpx.Response) -> AsyncIterator[tuple[str, dict]]:
    event = "message"
    data_lines: list[str] = []
    async for raw in response.aiter_lines():
        line = raw.rstrip("\r")
        if not line:
            if data_lines:
                raw_data = "\n".join(data_lines)
                try:
                    payload = json.loads(raw_data)
                except ValueError:
                    payload = {"text": raw_data}
                yield event, payload if isinstance(payload, dict) else {"value": payload}
            event, data_lines = "message", []
            continue
        if line.startswith(":"):
            if not data_lines:
                yield "heartbeat", {}
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        try:
            payload = json.loads("\n".join(data_lines))
        except ValueError:
            payload = {"text": "\n".join(data_lines)}
        yield event, payload if isinstance(payload, dict) else {"value": payload}
