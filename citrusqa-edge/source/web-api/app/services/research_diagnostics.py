"""Project runtime diagnostics to fixed fields before storing a turn audit."""

import re

_TOOLS = frozenset({"knowledge_search", "source_read", "academic_search", "web_search", "web_browse"})
_LEVELS = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max"})
_TIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


def research_setup(payload: dict) -> dict:
    setup = {}
    tier, level, tools = (payload.get(key) for key in ("model_tier", "thinking_level", "available_tools"))
    if isinstance(tier, str) and _TIER.fullmatch(tier):
        setup["model_tier"] = tier
    if isinstance(level, str) and level in _LEVELS:
        setup["thinking_level"] = level
    if isinstance(tools, list):
        setup["available_tools"] = sorted({tool for tool in tools if isinstance(tool, str) and tool in _TOOLS})
    return setup


def record_tool_completion(calls: dict, payload: dict) -> None:
    tool, ok = payload.get("name"), payload.get("ok")
    if payload.get("phase") == "end" and isinstance(tool, str) and tool in _TOOLS and isinstance(ok, bool):
        counts = calls.setdefault(tool, {"completed": 0, "failed": 0})
        counts["completed" if ok else "failed"] += 1
