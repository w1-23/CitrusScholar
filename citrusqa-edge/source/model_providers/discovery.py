"""Read available models from fixed provider HTTPS origins."""

import json
from pathlib import Path
import re

import httpx

MAX_RESPONSE = 2 * 1024 * 1024
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,199}")
PROVIDERS = {
    item["id"]: item
    for item in json.loads(Path(__file__).with_name("catalog.json").read_text(encoding="utf-8"))
}


class DiscoveryError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def discover(provider: str, api_key: str, *, transport=None) -> list[str]:
    origin = PROVIDERS.get(provider)
    if origin is None:
        raise DiscoveryError("unknown_provider")
    if not 1 <= len(api_key) <= 1024 or any(not 33 <= ord(char) <= 126 for char in api_key):
        raise DiscoveryError("invalid_key")
    url = f'{origin["baseUrl"]}/{origin["modelDiscovery"]}'
    result = bytearray()
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False, transport=transport) as client:
            async with client.stream("GET", url, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"}) as response:
                if response.status_code in {401, 403}:
                    raise DiscoveryError("provider_auth_failed")
                if response.status_code == 429:
                    raise DiscoveryError("provider_rate_limited")
                if response.status_code != 200:
                    raise DiscoveryError("provider_unavailable")
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(result) + len(chunk) > MAX_RESPONSE:
                        raise DiscoveryError("provider_response_too_large")
                    result.extend(chunk)
    except httpx.HTTPError:
        raise DiscoveryError("provider_unavailable") from None
    try:
        payload = json.loads(result)
    except (ValueError, RecursionError):
        raise DiscoveryError("invalid_provider_response") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise DiscoveryError("invalid_provider_response")
    models = {
        item["id"] for item in payload["data"]
        if isinstance(item, dict) and isinstance(item.get("id"), str) and MODEL_ID.fullmatch(item["id"])
    }
    return sorted(models)[:1000]
