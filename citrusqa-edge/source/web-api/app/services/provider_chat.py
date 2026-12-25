"""Text streaming through an authenticated user's selected provider."""

import json

import httpx

from ..errors import ApiError
from .provider_discovery import MODEL_ID, PROVIDERS

MAX_STREAM = 2 * 1024 * 1024


def validate(provider: str, model: str, key: str) -> str:
    selected = PROVIDERS.get(provider)
    if selected is None or not MODEL_ID.fullmatch(model):
        raise ApiError('invalid_provider_model', '请选择有效的厂商和模型', 400)
    if not 1 <= len(key) <= 1024 or any(not 33 <= ord(char) <= 126 for char in key):
        raise ApiError('invalid_provider_key', '请检查 API Key 的格式', 400)
    return selected['baseUrl'] + '/chat/completions'


async def stream_text(url, model, key, messages, *, transport=None):
    headers = {'Authorization': f'Bearer {key}', 'Accept': 'text/event-stream'}
    request = {'model': model, 'messages': messages, 'stream': True}
    expose_reasoning = url == PROVIDERS['deepseek']['baseUrl'] + '/chat/completions'
    received = 0
    pending = b''
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(45, connect=10), trust_env=False,
                                     follow_redirects=False, transport=transport) as client:
            async with client.stream('POST', url, headers=headers, json=request) as response:
                if response.status_code in (401, 403):
                    raise ApiError('provider_auth_failed', '厂商未接受该 API Key 或模型', 400)
                if response.status_code == 429:
                    raise ApiError('provider_rate_limited', '厂商请求受限，请检查额度或稍后重试', 429)
                if response.status_code != 200 or 'text/event-stream' not in response.headers.get('content-type', ''):
                    raise ApiError('provider_unavailable', '厂商模型暂不可用', 502)
                async for chunk in response.aiter_bytes():
                    received += len(chunk)
                    if received > MAX_STREAM:
                        break
                    lines = (pending + chunk).split(b'\n')
                    pending = lines.pop()
                    for line in lines:
                        if not line.startswith(b'data:'):
                            continue
                        payload = line[5:].strip()
                        if payload == b'[DONE]':
                            return
                        frame = json.loads(payload)
                        if not isinstance(frame, dict) or frame.get('error'):
                            raise ValueError('Provider returned an error frame')
                        for option in frame.get('choices') or []:
                            delta = option.get('delta') or {}
                            reasoning = delta.get('reasoning_content') if expose_reasoning else None
                            if isinstance(reasoning, str) and reasoning:
                                yield 'deepseek_reasoning', {'text': reasoning}
                            text = delta.get('content')
                            if isinstance(text, str) and text:
                                yield 'delta', {'text': text}
    except (httpx.HTTPError, AttributeError, TypeError, ValueError, RecursionError):
        raise ApiError('provider_stream_failed', '厂商模型回答中断，请重试', 502) from None
    raise ApiError('provider_stream_failed', '厂商模型回答未完整返回，请重试', 502)
