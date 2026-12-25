"""Run pinned anonymous search modules with a bounded, credential-free child."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil

from ..errors import ApiError

FREE_ENGINES = ("parallel", "exa")
_RUNNER = Path(__file__).with_name("free_search_runner.mjs")
_MAX_OUTPUT = 512 * 1024


class ProviderFailure(ApiError):
    def __init__(self, category: str, *, rate_limited: bool = False, cooldown: float = 0):
        self.category = category
        self.cooldown = cooldown
        if rate_limited or category == "quota":
            super().__init__("provider_quota", "搜索服务达到限额", 429)
        elif category == "timeout":
            super().__init__("provider_timeout", "搜索服务超时", 504)
        else:
            super().__init__("provider_unavailable", "搜索服务暂时不可用", 502)


class FreeSearch:
    def __init__(self, node: str, blocked_domains: tuple[str, ...], timeout: float):
        self._node = shutil.which(node)
        self.available = bool(self._node and _RUNNER.is_file())
        self._blocked_domains = blocked_domains
        self._timeout = min(timeout, 7)

    async def search(self, engine: str, query: str, limit: int) -> dict:
        if engine not in FREE_ENGINES or not self.available:
            raise ProviderFailure("configuration", cooldown=-1)
        request = json.dumps({"engine": engine, "query": query, "count": limit,
                              "blockedDomains": self._blocked_domains}).encode()
        process = None
        try:
            async with asyncio.timeout(self._timeout):
                process = await asyncio.create_subprocess_exec(
                    self._node, str(_RUNNER), env={}, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=_MAX_OUTPUT,
                )
                payload, _ = await process.communicate(request)
                if process.returncode or len(payload) > _MAX_OUTPUT:
                    raise ProviderFailure("invalid-response")
            result = json.loads(payload)
        except TimeoutError:
            raise ProviderFailure("timeout", cooldown=15) from None
        except OSError:
            raise ProviderFailure("configuration", cooldown=-1) from None
        except (ValueError, RecursionError):
            raise ProviderFailure("invalid-response") from None
        finally:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        if isinstance(result, dict) and isinstance(result.get("results"), list):
            return result
        categories = {"quota", "bot-wall", "auth", "transient", "timeout", "invalid-response", "unknown"}
        if isinstance(result, dict) and result.get("error") in categories:
            category = result["error"]
            delay = result.get("cooldown", 0)
            if type(delay) not in {int, float} or not -1 <= delay <= 604800:
                delay = 0
            rate_limited = result.get("rateLimited") is True
            if delay == 0 and category in {"transient", "timeout"}:
                delay = 60 if rate_limited else 15
            raise ProviderFailure(category, rate_limited=rate_limited, cooldown=delay)
        raise ProviderFailure("invalid-response")
