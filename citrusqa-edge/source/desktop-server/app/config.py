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


def _csv_env(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(dict.fromkeys(item.strip().lower() for item in _env(name, default).split(",") if item.strip()))


def _search_node() -> str:
    toolchain_node = Path.home() / "piScholar" / ".toolchain" / "node" / "bin" / "node"
    return _env("CITRUS_V3_SEARCH_NODE") or (str(toolchain_node) if toolchain_node.is_file() else "node")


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
    upstream_key: str = field(repr=False)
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
    enforce_official_inputs: bool = False
    backup_dir: Path = DEFAULT_RUNTIME / "backups"
    extras: dict = field(default_factory=dict)
    brave_search_key: str = field(default="", repr=False)
    tavily_key: str = field(default="", repr=False)
    registration_mode: str = "legacy"
    public_web_token: str = field(default="", repr=False)
    parallel_search_enabled: bool = True
    free_search_engines: tuple[str, ...] = ("parallel", "exa")
    paid_search_engines: tuple[str, ...] = ()
    search_blocked_domains: tuple[str, ...] = ()
    search_node: str = "node"
    knowledge_read_token: str = field(default="", repr=False)
    ragflow_evolved_dataset: str = ""
    ragflow_metadata_dataset: str = ""
    paper_task_a_registry: Path | None = None
    paper_task_a_asset_root: Path | None = None
    paper_task_a_ragflow_base: str = "http://127.0.0.1:9381"
    paper_task_a_ragflow_key: str = field(default="", repr=False)
    paper_task_a_ragflow_datasets: tuple[str, ...] = ()
    # Ordered upstream credential pool. Never included in repr/log output.
    upstream_keys: tuple[str, ...] = field(default=(), repr=False)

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
    pool_env = "CITRUS_V3_UPSTREAM_KEYS" if mode == "litellm" else "OPENCODE_API_KEYS"
    raw_pool = _env(pool_env) or key
    upstream_keys = tuple(dict.fromkeys(part.strip() for part in raw_pool.replace("\n", ",").split(",") if part.strip()))
    if key and key not in upstream_keys:
        upstream_keys = (key, *upstream_keys)
    registration_mode = _env("CITRUSQA_REGISTRATION_MODE", "legacy").lower()
    if registration_mode not in {"legacy", "phone"}:
        raise ValueError("CITRUSQA_REGISTRATION_MODE must be 'legacy' or 'phone'")
    registry = _env("PAPER_TASK_A_REGISTRY")
    asset_root = _env("PAPER_TASK_A_ASSET_ROOT")
    settings = Settings(
        registration_mode=registration_mode,
        runtime_dir=runtime,
        db_path=Path(_env("CITRUS_V3_DB", str(runtime / "app.sqlite3"))),
        jwt_secret=secret,
        jwt_ttl_seconds=int(_env("CITRUS_V3_JWT_TTL", "604800")),
        invite_required=_env("CITRUS_V3_INVITE_REQUIRED", "1") not in {"0", "false", "no"},
        bootstrap_admin=_env("CITRUS_V3_BOOTSTRAP_ADMIN"),
        upstream_mode=mode,
        upstream_base=base.rstrip("/"),
        upstream_key=key,
        upstream_keys=upstream_keys,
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
        parallel_search_enabled=_env("CITRUS_V3_PARALLEL_SEARCH", "1").lower() in {"1", "true", "yes"},
        free_search_engines=_csv_env("CITRUS_V3_FREE_SEARCH_ENGINES", "parallel,exa"),
        paid_search_engines=_csv_env("CITRUS_V3_PAID_SEARCH_ENGINES"),
        search_blocked_domains=_csv_env("CITRUS_V3_SEARCH_BLOCKED_DOMAINS"),
        search_node=_search_node(),
        public_web_token=_env("CITRUS_PUBLIC_WEB_TOKEN"),
        knowledge_read_token=_env("CITRUS_KNOWLEDGE_READ_TOKEN"),
        ragflow_evolved_dataset=_env("RAGFLOW_EVOLVED_DATASET"),
        ragflow_metadata_dataset=_env("RAGFLOW_METADATA_DATASET"),
        paper_task_a_registry=Path(registry).expanduser() if registry else None,
        paper_task_a_asset_root=Path(asset_root).expanduser() if asset_root else None,
        paper_task_a_ragflow_base=_env("PAPER_TASK_A_RAGFLOW_BASE", "http://127.0.0.1:9381").rstrip("/"),
        paper_task_a_ragflow_key=_env("PAPER_TASK_A_RAGFLOW_KEY"),
        paper_task_a_ragflow_datasets=tuple(item.strip() for item in _env("PAPER_TASK_A_RAGFLOW_DATASETS").split(",") if item.strip()),
        release_dir=Path(_env("CITRUS_V3_RELEASE_DIR", str(runtime / "releases"))),
        request_timeout=float(_env("CITRUS_V3_TIMEOUT", "90")),
        daily_token_limit=int(_env("CITRUS_V3_DAILY_TOKEN_LIMIT", "0")),
        enforce_official_inputs=_env("CITRUS_V3_ENFORCE_OFFICIAL_INPUTS", "0") == "1",
        backup_dir=Path(_env("CITRUS_V3_BACKUP_DIR", str(runtime / "backups"))),
    )
    return settings


def with_secret(settings: Settings, secret: str) -> Settings:
    return replace(settings, jwt_secret=secret)
