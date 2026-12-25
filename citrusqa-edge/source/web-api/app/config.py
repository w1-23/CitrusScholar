"""Process configuration for the standalone web product.

The web product owns its env file, database and account credentials. It accesses
the shared corpus, public tools and official model gateway through protected
loopback bridges.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = PROJECT_ROOT / ".runtime" / "api.env"


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _env(name: str, values: dict[str, str], default: str = "") -> str:
    value = os.environ.get(name)
    if value is None:
        value = values.get(name, default)
    return str(value).strip()


def _int(name: str, values: dict[str, str], default: int) -> int:
    raw = _env(name, values)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _float(name: str, values: dict[str, str], default: float) -> float:
    raw = _env(name, values)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _bool(name: str, values: dict[str, str], default: bool = False) -> bool:
    raw = _env(name, values).lower()
    return raw in {"1", "true", "yes", "on"} if raw else default


@dataclass(frozen=True, slots=True)
class SmtpSettings:
    host: str = ""
    port: int = 465
    username: str = ""
    password: str = field(default="", repr=False)
    sender: str = ""
    use_tls: bool = True

    @property
    def configured(self) -> bool:
        return bool(self.host and self.sender)


@dataclass(frozen=True, slots=True)
class Settings:
    app_name: str
    environment: str
    runtime_dir: Path
    db_path: Path
    frontend_dir: Path
    public_base_url: str
    # auth
    jwt_secret: str
    jwt_ttl_seconds: int
    registration_mode: str          # invite | email | open | phone
    invite_code: str
    invite_max_uses: int
    admin_token: str
    internal_token: str
    password_min_length: int
    # retention / privacy
    conversation_retention_days: int
    context_idle_minutes: int
    upload_ttl_minutes: int
    audit_retention_days: int
    session_max_mb: int
    # limits
    daily_question_limit: int
    max_question_chars: int
    max_image_mb: int
    rate_limit_per_minute: int
    registration_per_hour: int
    concurrency_limit: int
    queue_size: int
    queue_timeout: float
    bootstrap_admin_username: str
    bootstrap_admin_password: str = field(repr=False)
    # model (OpenCode Go, proxied to the Pi runtime)
    upstream_base: str
    upstream_key: str = field(repr=False)
    upstream_model: str
    upstream_timeout: float
    user_agent: str
    model_tier: str
    max_output_tokens: int
    # external scholarly databases
    academic_enabled: bool
    academic_timeout: float
    academic_cache_seconds: int
    # Pi runtime
    runtime_base: str
    runtime_token: str
    runtime_timeout: float
    # desktop download channel (read-only manifest)
    desktop_release_dir: Path
    desktop_version: str
    smtp: SmtpSettings = field(default_factory=SmtpSettings)
    support_email: str = ""
    desktop_registration_mode: str = "invite"
    public_web_token: str = field(default="", repr=False)
    knowledge_read_token: str = field(default="", repr=False)
    public_web_port: int = 8083

    @classmethod
    def load(cls, env_file: Path | None = None) -> "Settings":
        path = Path(env_file) if env_file else DEFAULT_ENV_FILE
        values = _read_env_file(path)
        runtime = Path(_env("CITRUSWEB_RUNTIME", values) or (PROJECT_ROOT / ".runtime")).expanduser()
        frontend = Path(_env("CITRUSWEB_FRONTEND", values) or (PROJECT_ROOT / "web" / "dist")).expanduser()
        release = Path(_env("CITRUSWEB_DESKTOP_RELEASE_DIR", values) or "").expanduser()
        registration = _env("CITRUSWEB_REGISTRATION_MODE", values, "invite").lower()
        if registration not in {"open", "email", "invite", "phone"}:
            registration = "invite"
        desktop_registration = _env("CITRUSWEB_DESKTOP_REGISTRATION_MODE", values).lower()
        return cls(
            app_name=_env("CITRUSWEB_APP_NAME", values, "科研知识问答"),
            environment=_env("CITRUSWEB_ENV", values, "production"),
            runtime_dir=runtime,
            db_path=Path(_env("CITRUSWEB_DB", values) or (runtime / "web.sqlite3")).expanduser(),
            frontend_dir=frontend,
            public_base_url=_env("CITRUSWEB_PUBLIC_BASE_URL", values, ""),
            jwt_secret=_env("CITRUSWEB_JWT_SECRET", values) or "dev-only-change-me",
            jwt_ttl_seconds=_int("CITRUSWEB_JWT_TTL", values, 7 * 24 * 3600),
            registration_mode=registration,
            desktop_registration_mode="phone" if desktop_registration == "phone" else "invite",
            invite_code=_env("CITRUSWEB_INVITE_CODE", values),
            invite_max_uses=_int("CITRUSWEB_INVITE_MAX_USES", values, 100),
            admin_token=_env("CITRUSWEB_ADMIN_TOKEN", values),
            internal_token=_env("CITRUSWEB_INTERNAL_TOKEN", values),
            password_min_length=_int("CITRUSWEB_PASSWORD_MIN", values, 8),
            conversation_retention_days=_int("CITRUSWEB_RETENTION_DAYS", values, 7),
            context_idle_minutes=_int("CITRUSWEB_CONTEXT_IDLE_MINUTES", values, 120),
            upload_ttl_minutes=_int("CITRUSWEB_UPLOAD_TTL_MINUTES", values, 30),
            audit_retention_days=_int("CITRUSWEB_AUDIT_RETENTION_DAYS", values, 30),
            session_max_mb=_int("CITRUSWEB_SESSION_MAX_MB", values, 64),
            daily_question_limit=_int("CITRUSWEB_DAILY_QUESTION_LIMIT", values, 10),
            max_question_chars=_int("CITRUSWEB_MAX_QUESTION_CHARS", values, 2000),
            max_image_mb=_int("CITRUSWEB_MAX_IMAGE_MB", values, 8),
            rate_limit_per_minute=_int("CITRUSWEB_RATE_LIMIT_PER_MINUTE", values, 20),
            registration_per_hour=_int("CITRUSWEB_REGISTRATION_PER_HOUR", values, 20),
            concurrency_limit=_int("CITRUSWEB_CONCURRENCY", values, 3),
            queue_size=_int("CITRUSWEB_QUEUE_SIZE", values, 20),
            queue_timeout=_float("CITRUSWEB_QUEUE_TIMEOUT", values, 30.0),
            bootstrap_admin_username=_env("CITRUSWEB_BOOTSTRAP_ADMIN", values),
            bootstrap_admin_password=_env("CITRUSWEB_BOOTSTRAP_ADMIN_PASSWORD", values),
            upstream_base=_env("CITRUSWEB_MODEL_BASE", values, "https://opencode.ai/inference/go/openai/v1").rstrip("/"),
            upstream_key=_env("CITRUSWEB_MODEL_KEY", values),
            upstream_model=_env("CITRUSWEB_MODEL", values, "deepseek-v4.1-flash"),
            upstream_timeout=_float("CITRUSWEB_MODEL_TIMEOUT", values, 120.0),
            user_agent=_env("CITRUSWEB_USER_AGENT", values, "CitrusWeb/1.0"),
            model_tier=_env("CITRUSWEB_MODEL_TIER", values, "fast"),
            max_output_tokens=max(0, _int("CITRUSWEB_MAX_OUTPUT_TOKENS", values, 0)),
            academic_enabled=_bool("CITRUSWEB_ACADEMIC", values, True),
            academic_timeout=_float("CITRUSWEB_ACADEMIC_TIMEOUT", values, 130.0),
            academic_cache_seconds=_int("CITRUSWEB_ACADEMIC_CACHE_SECONDS", values, 3600),
            runtime_base=_env("CITRUSWEB_RUNTIME_BASE", values, "http://127.0.0.1:8200").rstrip("/"),
            runtime_token=_env("CITRUSWEB_INTERNAL_TOKEN", values),
            runtime_timeout=_float("CITRUSWEB_RUNTIME_TIMEOUT", values, 300.0),
            public_web_token=_env("CITRUS_PUBLIC_WEB_TOKEN", values),
            knowledge_read_token=_env("CITRUS_KNOWLEDGE_READ_TOKEN", values),
            public_web_port=_int("CITRUS_PUBLIC_WEB_PORT", values, 8083),
            desktop_release_dir=release,
            desktop_version=_env("CITRUSWEB_DESKTOP_VERSION", values, ""),
            support_email=_env("CITRUSWEB_SUPPORT_EMAIL", values, "").strip(),
            smtp=SmtpSettings(
                host=_env("CITRUSWEB_SMTP_HOST", values),
                port=_int("CITRUSWEB_SMTP_PORT", values, 465),
                username=_env("CITRUSWEB_SMTP_USER", values),
                password=_env("CITRUSWEB_SMTP_PASSWORD", values),
                sender=_env("CITRUSWEB_SMTP_FROM", values),
                use_tls=_bool("CITRUSWEB_SMTP_TLS", values, True),
            ),
        )

    def ensure_runtime(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("uploads", "tmp", "logs", "pi", "sessions"):
            (self.runtime_dir / sub).mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.runtime_dir, 0o700)
        except OSError:
            pass

    @property
    def model_configured(self) -> bool:
        return bool(self.upstream_base and self.upstream_key)

    @property
    def retrieval_configured(self) -> bool:
        return len(self.knowledge_read_token) >= 32

    @property
    def email_configured(self) -> bool:
        return self.smtp.configured

    def public_site_config(self) -> dict:
        return {
            "product": self.app_name,
            "tagline": "独立科研知识问答服务",
            "registration_mode": self.registration_mode,
            "desktop_registration_mode": self.desktop_registration_mode,
            "invite_required": self.registration_mode == "invite",
            "invite_max_uses": self.invite_max_uses,
            "concurrency": {"limit": self.concurrency_limit, "queue": self.queue_size},
            "email_verification": self.registration_mode == "email" and self.smtp.configured,
            "retention_days": self.conversation_retention_days,
            "context_idle_minutes": self.context_idle_minutes,
            "max_question_chars": self.max_question_chars,
            "max_image_mb": self.max_image_mb,
            "daily_question_limit": self.daily_question_limit,
            "knowledge_enabled": self.retrieval_configured,
            "academic_enabled": self.academic_enabled,
            "desktop_version": self.desktop_version,
            "support_email": self.support_email if re.fullmatch(r"[A-Z0-9._+%-]+@[A-Z0-9.-]+\.[A-Z]{2,}", self.support_email, re.I | re.ASCII) else "",
        }


def load_settings(env_file: Path | None = None) -> Settings:
    return Settings.load(env_file)
