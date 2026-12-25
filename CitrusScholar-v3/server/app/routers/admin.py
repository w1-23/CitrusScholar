"""Admin console API: integration status, masked credential maintenance, audit.

Secrets are never returned. Writes go to .runtime/env (0600) and take effect after
the gateway restarts; the response says so explicitly.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..deps import admin_user, state_of
from ..errors import ApiError
from ..services.users import User
from ..state import AppState

router = APIRouter(prefix="/admin/v1", tags=["admin"])

ALLOWED = {
    "OPENCODE_API_KEY": "OpenCode Go 模型密钥",
    "DEEPSEEK_API_KEY": "DeepSeek 搜索/抓取密钥",
    "BRAVE_SEARCH_API_KEY": "Brave Search API Key",
    "TAVILY_API_KEY": "Tavily API Key",
    "RAGFLOW_API_KEY": "RAGFlow API Key",
    "RAGFLOW_BASE": "RAGFlow 地址",
    "RAGFLOW_DATASET": "RAGFlow 数据集 ID",
}
_LINE = re.compile(r"^[A-Z0-9_]+=.*$")


class IntegrationBody(BaseModel):
    name: str = Field(min_length=3, max_length=64)
    value: str = Field(default="", max_length=4096)


def _env_path(state: AppState) -> Path:
    return state.settings.runtime_dir / "env"


def _read_env(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value
    return data


def _write_env(path: Path, values: dict[str, str]) -> None:
    """Rewrite known keys in place, preserving comments and ordering."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        match = re.match(r"^([A-Z0-9_]+)=", line)
        if match and match.group(1) in values:
            key = match.group(1)
            out.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in values.items():
        if key not in seen:
            out.append(f"{key}={value}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _mask(value: str) -> str:
    if not value:
        return ""
    return ("****" + value[-4:]) if len(value) > 4 else "****"


@router.get("/overview")
def overview(request: Request, admin: User = Depends(admin_user)) -> dict:
    state: AppState = state_of(request)
    env = _read_env(_env_path(state))
    users = state.users.list_users()
    invites = state.users.list_invites()
    today = state.quota.summary(admin.id)["day"]
    usage = state.db.query("SELECT COALESCE(SUM(total_tokens),0) t, COUNT(*) c FROM usage_records WHERE day=?", (today,))
    audit_count = state.db.query("SELECT COUNT(*) c FROM audit_log")[0]["c"]
    knowledge = state.engine.health()
    return {
        "users": {"total": len(users), "active": sum(1 for u in users if u["status"] == "active"),
                  "admins": sum(1 for u in users if u["role"] == "admin")},
        "invites": {"total": len(invites), "used": sum(1 for i in invites if i["used_by"])},
        "usage_today": {"tokens": int(usage[0]["t"]), "requests": int(usage[0]["c"]), "day": today},
        "audit_records": audit_count,
        "integrations": [
            {"name": key, "label": label, "configured": bool(env.get(key)),
             "masked": _mask(env.get(key, "")), "env_var": key}
            for key, label in ALLOWED.items()
        ],
        "knowledge": {
            "engine": knowledge.get("engine"),
            "ragflow": knowledge.get("ragflow", {}).get("status"),
            "dataset": knowledge.get("dataset", {}),
            "mapping": knowledge.get("mapping", {}),
        },
        "upstream": {
            "mode": state.settings.upstream_mode,
            "configured": bool(state.settings.upstream_key),
            "base": state.settings.upstream_base,
        },
    }


@router.post("/integrations")
def set_integration(body: IntegrationBody, request: Request, admin: User = Depends(admin_user)) -> dict:
    state: AppState = state_of(request)
    name = body.name.strip().upper()
    if name not in ALLOWED:
        raise ApiError("unknown_integration", f"不支持的配置项: {name}", 400)
    value = body.value.strip()
    if name.endswith("_KEY") and value and not re.match(r"^[A-Za-z0-9._\-]{8,512}$", value):
        raise ApiError("bad_value", "密钥格式不正确", 400)
    path = _env_path(state)
    _write_env(path, {name: value})
    state.audit.record("admin.integration", user_id=admin.id, target=name, detail={"configured": bool(value)})
    return {"name": name, "configured": bool(value), "masked": _mask(value), "restart_required": True}


@router.get("/audit")
def audit(request: Request, limit: int = Query(default=50, ge=1, le=500), admin: User = Depends(admin_user)) -> dict:
    state: AppState = state_of(request)
    return {"records": state.audit.recent(limit)}


@router.get("/usage")
def usage(request: Request, days: int = Query(default=7, ge=1, le=90), admin: User = Depends(admin_user)) -> dict:
    state: AppState = state_of(request)
    rows = state.db.query(
        "SELECT day, SUM(total_tokens) tokens, COUNT(*) requests FROM usage_records"
        " GROUP BY day ORDER BY day DESC LIMIT ?",
        (days,),
    )
    return {"days": [dict(r) for r in rows]}


@router.get("/knowledge")
def knowledge(request: Request, admin: User = Depends(admin_user)) -> dict:
    return state_of(request).engine.health()


@router.post("/probe")
async def probe(request: Request, admin: User = Depends(admin_user)) -> dict:
    """Real round trip to the configured upstream; 503 when the key is absent."""
    state: AppState = state_of(request)
    tier = state.settings.default_tier
    result = await state.upstream.probe(tier)
    state.audit.record("admin.probe", user_id=admin.id, target=tier)
    return {
        "mode": state.settings.upstream_mode,
        "base": state.settings.upstream_base,
        "tier": tier,
        "tested_at": int(time.time()),
        **result,
    }


@router.post("/password")
def rotate_token_secret(request: Request, admin: User = Depends(admin_user)) -> dict:
    """Rotate the JWT signing key; every existing session becomes invalid."""
    state: AppState = state_of(request)
    key_file = state.settings.runtime_dir / "jwt.key"
    secret = secrets.token_urlsafe(48)
    key_file.write_text(secret, encoding="utf-8")
    os.chmod(key_file, 0o600)
    state.audit.record("admin.jwt_rotate", user_id=admin.id)
    return {"rotated": True, "restart_required": True}
