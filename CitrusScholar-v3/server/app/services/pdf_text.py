"""Bounded public document text extraction, separate from the gateway process."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

from ..errors import ApiError

MAX_BYTES = 2 * 1024 * 1024
WORKER = Path(__file__).with_name("pdf_text_worker.py")


def available() -> bool:
    return sys.platform.startswith("linux") and importlib.util.find_spec("pypdf") is not None


def unavailable() -> ApiError:
    return ApiError("browse_pdf_unsupported", "当前无法在线提取 PDF 正文，请打开原始链接", 415,
                    detail={"manual_open": True})


async def extract(data: bytes, max_chars: int) -> dict:
    if not available():
        raise unavailable()
    if len(data) > MAX_BYTES or not data.startswith(b"%PDF-"):
        raise ApiError("browse_pdf_unreadable", "PDF 过大或格式无效，请打开原始链接", 422,
                       detail={"manual_open": True})
    worker = await asyncio.create_subprocess_exec(sys.executable, "-I", "-B", str(WORKER), str(max_chars),
                                                  env={"LC_ALL": "C.UTF-8"}, stdin=asyncio.subprocess.PIPE,
                                                  stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(5):
            output, _ = await worker.communicate(data)
        if worker.returncode or len(output) > 400_000:
            raise ValueError("PDF parser failed")
        result = json.loads(output)
        if not isinstance(result.get("markdown"), str) or not result["markdown"].strip():
            raise ValueError("PDF contains no readable text")
        return result
    except (TimeoutError, ValueError):
        raise ApiError("browse_pdf_unreadable", "PDF 无法在线读取，请打开原始链接", 422,
                       detail={"manual_open": True}) from None
    finally:
        if worker.returncode is None:
            try:
                worker.kill()
            except ProcessLookupError:
                pass
            await worker.wait()
