"""Account preferences and their model-facing representation for a new turn."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..errors import ApiError

if TYPE_CHECKING:
    from ..db import Database

SCHEMA = """
CREATE TABLE IF NOT EXISTS response_preferences (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    record_json TEXT NOT NULL
);
"""

CustomText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
ManualText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Preset(Record):
    preset: str = Field(min_length=1, max_length=25)


class Custom(Record):
    custom: CustomText


Selection = Preset | Custom


class PreferenceFields(Record):
    detail: Selection
    freshness: Selection
    literature: Selection
    language: Selection
    thinking: Selection


class StructuredPreferences(Record):
    mode: Literal["structured"]
    fields: PreferenceFields


class ManualPreferences(Record):
    mode: Literal["manual"]
    text: ManualText


Preferences = Annotated[StructuredPreferences | ManualPreferences, Field(discriminator="mode")]

GUIDANCE = {
    "detail": ("回答详略", {"concise": "先给结论，保留必要证据。", "standard": "写清结论、依据和必要限制。", "detailed": "充分解释背景、证据、适用条件与局限。"}),
    "freshness": ("信息时效", {"as_needed": "按问题需要兼顾基础与近期研究。", "latest": "优先核查近期进展，注明关键资料的日期。", "background": "优先介绍成熟共识和基础背景。"}),
    "literature": ("文献依据", {"as_needed": "按问题需要引用可核验来源。", "high_impact_journals": "优先引用该领域公认的高水平期刊文献，并核对结论与问题的相关性。", "reviews": "优先引用可靠的综述或系统综述。", "peer_reviewed": "优先引用同行评审文献。", "primary": "优先引用原始研究及可查证的一手资料。"}),
    "language": ("回答语言", {"zh-CN": "用简体中文回答。", "en": "用英语回答。", "match": "跟随问题使用的语言。"}),
}
THINKING_LEVELS = {"off", "low", "high", "xhigh"}
THINKING_ALIASES = {
    **{level: level for level in THINKING_LEVELS},
    "关闭": "off", "低": "low", "高": "high", "极高": "xhigh",
    "关闭档": "off", "低档": "low", "高档": "high", "极高档": "xhigh",
    "model_default": "model_default", "模型默认": "model_default",
}
THINKING_DIRECTIVE = re.compile(r"^\s*(?:推理强度|推理档位|thinking level)\s*[:：]\s*([^\s。.!！]+)[。.!！]?\s*$", re.IGNORECASE)
NATURAL_THINKING_DIRECTIVE = re.compile(r"^\s*推理档位\s*用\s*(关闭档?|低档?|高档?|极高档?|模型默认)[。.!！]?\s*$")


def read_preferences(db: Database, user_id: str) -> dict | None:
    row = db.fetch_one("SELECT record_json FROM response_preferences WHERE user_id = ?", (user_id,))
    return json.loads(row["record_json"]) if row else None


def save_preferences(db: Database, user_id: str, record: Preferences) -> dict:
    data = record.model_dump()
    if isinstance(record, StructuredPreferences):
        for key, item in data["fields"].items():
            value = item.get("preset")
            choices = THINKING_LEVELS | {"model_default"} if key == "thinking" else GUIDANCE[key][1]
            if value is not None and value not in choices:
                raise ApiError("invalid_response_preferences", "请选择有效的回答偏好", 422)
    db.execute(
        "INSERT INTO response_preferences (user_id, record_json) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET record_json = excluded.record_json",
        (user_id, json.dumps(data, ensure_ascii=False)),
    )
    return data


def requested_level(record: dict) -> str | None:
    if record["mode"] == "structured":
        field = record["fields"]["thinking"]
        exact = THINKING_ALIASES.get(field.get("preset", field.get("custom", "")).rstrip("。.!！").casefold())
        if exact:
            return exact if exact in THINKING_LEVELS else None
        text = field.get("custom", "")
    else:
        text = record["text"]
    levels = set()
    for line in text.splitlines():
        match = THINKING_DIRECTIVE.fullmatch(line) or NATURAL_THINKING_DIRECTIVE.fullmatch(line)
        if match and (level := THINKING_ALIASES.get(match[1].casefold())):
            levels.add(level)
    if len(levels) == 1 and (level := levels.pop()) in THINKING_LEVELS:
        return level
    return None


def resolve_thinking_level(model: dict, override: str | None, record: dict | None) -> str | None:
    supported = model.get("thinking_levels", [])
    if override is not None:
        if override not in supported:
            raise ApiError("thinking_level_unsupported", "此模型不支持所选推理强度", 400)
        return override
    level = requested_level(record) if record else None
    return level if level in supported else None


def preference_guidance(record: dict) -> str:
    if record["mode"] == "manual":
        return f"如偏好未指定回答语言，默认用简体中文。\n{record['text']}"
    fields = record["fields"]
    lines = []
    for key, (title, choices) in GUIDANCE.items():
        item = fields[key]
        value = item["custom"] if "custom" in item else choices[item["preset"]]
        lines.append(f"{title}：{value}")
    if custom := fields["thinking"].get("custom"):
        lines.append(f"推理偏好：{custom}")
    return "\n".join(lines)


def append_guidance(text: str, guidance: str) -> str:
    if not guidance:
        return text
    return f"{text}\n\n【我的回答偏好（本题明确要求优先）】\n{guidance}".lstrip()
