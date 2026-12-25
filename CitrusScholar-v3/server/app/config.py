"""Process configuration. Values come from the environment or private runtime files."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUNTIME = PROJECT_ROOT / ".runtime"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@dataclass(frozen=True, slots=True)
class ModelTier:
    """A user-visible tier mapped to one server-side upstream model."""

    tier_id: str
    display_name: str
    upstream_model: str
    context_window: int
    max_output_tokens: int
    capabilities: tuple[str, ...] = ()

    def catalog_entry(self) -> dict:
        return {
            "model_id": self.tier_id,
            "display_name": self.display_name,
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "capabilities": list(self.capabilities),
            "enabled": True,
        }


@dataclass(frozen=True, slots=True)
class Settings:
    runtime_dir: Path
    db_path: Path
    jwt_secret: str
    jwt_ttl_seconds: int
    invite_required: bool
    bootstrap_admin: str
    # model gateway
    upstream_mode: str          # opencode | litellm
    upstream_base: str
    upstream_key: str
    upstream_session: str       # fallback x-opencode-session when the client sends none
    user_agent: str
    model_tiers: tuple[ModelTier, ...]
    default_tier: str
    # knowledge
    ragflow_base: str
    ragflow_key: str
    ragflow_dataset: str
    corpus_dir: Path
    ragflow_map_db: Path
    # web
    deepseek_key: str
    deepseek_base: str
    # ops
    release_dir: Path
    request_timeout: float = 60.0
    daily_token_limit: int = 0
    backup_dir: Path = DEFAULT_RUNTIME / "backups"
    extras: dict = field(default_factory=dict)
    brave_search_key: str = field(default="", repr=False)
    tavily_key: str = field(default="", repr=False)

    @property
    def knowledge_index_dir(self) -> Path:
        return self.runtime_dir / "knowledge"

    def ensure_runtime(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)


DEFAULT_TIERS = (
    {
        "tier_id": "fast",
        "display_name": "快速",
        "upstream_model": "deepseek-v4.1-flash",
        "context_window": 1000000,
        "max_output_tokens": 32768,
        "capabilities": ["tools", "stream"],
    },
    {
        "tier_id": "standard",
        "display_name": "标准",
        "upstream_model": "deepseek-v4.1-flash",
        "context_window": 1000000,
        "max_output_tokens": 65536,
        "capabilities": ["tools", "reasoning", "vision", "stream"],
    },
    {
        "tier_id": "deep",
        "display_name": "深度",
        "upstream_model": "deepseek-v4-pro",
        "context_window": 1000000,
        "max_output_tokens": 131072,
        "capabilities": ["tools", "reasoning", "stream"],
    },
)


def _tiers(path: Path) -> tuple[ModelTier, ...]:
    raw = _load_json(path).get("tiers") or list(DEFAULT_TIERS)
    out = []
    for item in raw:
        out.append(
            ModelTier(
                tier_id=item["tier_id"],
                display_name=item.get("display_name", item["tier_id"]),
                upstream_model=item["upstream_model"],
                context_window=int(item.get("context_window", 1000000)),
                max_output_tokens=int(item.get("max_output_tokens", 65536)),
                capabilities=tuple(item.get("capabilities", ())),
            )
        )
    return tuple(out)


def _load_env_file(path: Path) -> None:
    """Make CLI tools behave like the systemd unit: read the private env file."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value)


def load_settings() -> Settings:
    runtime = Path(_env("CITRUS_V3_RUNTIME", str(DEFAULT_RUNTIME))).expanduser()
    _load_env_file(runtime / "env")
    secret = _env("CITRUS_V3_JWT_SECRET")
    if not secret:
        secret_file = runtime / "jwt.key"
        if secret_file.is_file():
            secret = secret_file.read_text(encoding="utf-8").strip()
    mode = _env("CITRUS_V3_UPSTREAM_MODE", "opencode")
    if mode == "litellm":
        base = _env("CITRUS_V3_LITELLM_BASE", "http://127.0.0.1:4000/v1")
        key = _env("CITRUS_V3_LITELLM_KEY") or _env("OPENCODE_API_KEY")
    else:
        base = _env("CITRUS_V3_OPENCODE_BASE", "https://opencode.ai/inference/go/openai/v1")
        key = _env("OPENCODE_API_KEY")
    settings = Settings(
        runtime_dir=runtime,
        db_path=Path(_env("CITRUS_V3_DB", str(runtime / "app.sqlite3"))),
        jwt_secret=secret,
        jwt_ttl_seconds=int(_env("CITRUS_V3_JWT_TTL", "604800")),
        invite_required=_env("CITRUS_V3_INVITE_REQUIRED", "1") not in {"0", "false", "no"},
        bootstrap_admin=_env("CITRUS_V3_BOOTSTRAP_ADMIN"),
        upstream_mode=mode,
        upstream_base=base.rstrip("/"),
        upstream_key=key,
        upstream_session=_env("CITRUS_V3_UPSTREAM_SESSION", ""),
        user_agent=_env("CITRUS_V3_USER_AGENT", "CitrusScholar-V3/3.1"),
        model_tiers=_tiers(runtime / "models.json"),
        default_tier=_env("CITRUS_V3_DEFAULT_TIER", "standard"),
        ragflow_base=_env("RAGFLOW_BASE", _env("CITRUS_V3_RAGFLOW_BASE", "http://127.0.0.1:9380")).rstrip("/"),
        ragflow_key=_env("RAGFLOW_API_KEY", _env("CITRUS_V3_RAGFLOW_KEY")),
        ragflow_dataset=_env("RAGFLOW_DATASET", _env("CITRUS_V3_RAGFLOW_DATASET")),
        corpus_dir=Path(_env("CITRUS_V3_CORPUS_DIR", str(PROJECT_ROOT / "corpus" / "raw"))),
        ragflow_map_db=Path(_env("CITRUS_V3_RAGFLOW_MAP", str(runtime / "ragflow-map.sqlite3"))),
        deepseek_key=_env("DEEPSEEK_API_KEY", _env("CITRUS_V3_DEEPSEEK_KEY")),
        deepseek_base=_env("DEEPSEEK_BASE", _env("CITRUS_V3_DEEPSEEK_BASE", "https://api.deepseek.com")).rstrip("/"),
        brave_search_key=_env("BRAVE_SEARCH_API_KEY", _env("BRAVE_API_KEY")),
        tavily_key=_env("TAVILY_API_KEY"),
        release_dir=Path(_env("CITRUS_V3_RELEASE_DIR", str(runtime / "releases"))),
        request_timeout=float(_env("CITRUS_V3_TIMEOUT", "90")),
        daily_token_limit=int(_env("CITRUS_V3_DAILY_TOKEN_LIMIT", "0")),
        backup_dir=Path(_env("CITRUS_V3_BACKUP_DIR", str(runtime / "backups"))),
    )
    return settings


def with_secret(settings: Settings, secret: str) -> Settings:
    return replace(settings, jwt_secret=secret)
