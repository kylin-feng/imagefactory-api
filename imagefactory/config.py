"""Runtime configuration.

All settings come from environment variables (an optional ``.env`` file is
loaded first, without overriding variables that are already set).  The module
is deliberately import-safe: nothing is read from the environment until
:func:`load_config` is called, so tests can construct configurations freely.

Secure defaults are fail-closed.  If a required secret is missing the process
refuses to start.  ``ALLOW_INSECURE_DEFAULTS=1`` exists only for local
playgrounds and prints a loud warning; it must never be used in production.
"""
from __future__ import annotations

import math
import os
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, MutableMapping, Optional, Tuple

_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(?::\d{1,5})?$")
_HOST_RE = re.compile(r"^\.?[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,253})$")

DEV_JWT_SECRET = "dev-only-jwt-secret-change-me-please-32b"
DEV_ADMIN_SECRET = "dev-only-admin-secret-change-me-please"
DEV_BAILIAN_KEY = ""

_PLACEHOLDER_PREFIXES = (
    "replace-with",
    "replace_with",
    "your-",
    "your_",
    "changeme",
    "change-me",
    "change_me",
    "dev-only",
    "dummy",
    "example-",
    "example_",
    "sk-your-",
)


def _looks_like_placeholder(value: str) -> bool:
    return value.strip().lower().startswith(_PLACEHOLDER_PREFIXES)


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or malformed."""

    def __init__(self, problems):
        self.problems: Tuple[str, ...] = tuple(problems)
        super().__init__(
            "invalid configuration:\n" + "\n".join(f"  - {p}" for p in self.problems)
        )


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 8878
    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = "imagefactory"
    db_password: str = ""
    db_name: str = "imagefactory"
    db_connect_timeout: int = 5
    db_connect_retries: int = 1
    db_retry_delay: float = 1.0
    db_auto_migrate: bool = True

    bailian_api_key: str = ""
    bailian_url: str = (
        "https://dashscope.aliyuncs.com/api/v1/services/aigc/"
        "text2image/image-synthesis"
    )
    bailian_query_url: str = "https://dashscope.aliyuncs.com/api/v1/tasks/"
    bailian_allowed_hosts: Tuple[str, ...] = ("dashscope.aliyuncs.com",)
    image_model: str = "wanx2.1-t2i-turbo"

    jwt_secret: str = ""
    jwt_ttl_seconds: int = 86400
    admin_secret: str = ""

    init_credits: int = 10
    gen_cost: int = 3
    generate_limit_per_hour: int = 20
    register_limit_per_hour: int = 5
    login_max_failures: int = 5
    login_window_seconds: int = 900
    redeem_limit_per_hour: int = 10
    admin_max_failures: int = 5
    admin_window_seconds: int = 600

    task_timeout_seconds: int = 1800
    sweep_interval_seconds: int = 60
    poll_limit_per_minute: int = 120

    max_body_bytes: int = 1_048_576
    max_workers: int = 32
    socket_timeout_seconds: int = 15
    allowed_origins: Tuple[str, ...] = ()
    public_base_url: str = ""
    image_archive_dir: Optional[str] = None
    public_gallery: bool = True
    trust_proxy: bool = False
    log_level: str = "INFO"
    allow_insecure_defaults: bool = False

    @property
    def cors_allow_all(self) -> bool:
        return "*" in self.allowed_origins


def load_dotenv(
    path: str | os.PathLike[str] = ".env",
    environ: Optional[MutableMapping[str, str]] = None,
) -> bool:
    """Minimal ``.env`` loader.

    Supports ``KEY=value``, optional ``export`` prefix, single/double quotes and
    full-line comments.  It does *not* support interpolation or multiline
    values.  Existing environment variables always win; for duplicate keys
    inside the file the last literal value wins (so appending a generated
    secret below an empty placeholder works).  Returns True if the file was
    read.
    """
    env = environ if environ is not None else os.environ
    loaded = set()
    p = Path(path)
    if not p.is_file():
        return False
    if p.stat().st_size > 64 * 1024:
        raise ConfigError([f"{p}: .env file is larger than 64 KiB"])
    try:
        text = p.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError([f"{p}: .env must be UTF-8 encoded ({exc})"]) from exc
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            raise ConfigError([f"{p}:{lineno}: expected KEY=value"])
        key, value = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            raise ConfigError([f"{p}:{lineno}: invalid variable name {key!r}"])
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key not in env or key in loaded:
            env[key] = value
            loaded.add(key)
    return True


def _get(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name)
    return default if value is None or value == "" else value


def _get_bool(env: Mapping[str, str], name: str, default: bool, problems) -> bool:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    problems.append(f"{name} must be a boolean (1/0, true/false)")
    return default


def _get_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    problems,
    minimum: int,
    maximum: int,
) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        problems.append(f"{name} must be an integer, got {raw!r}")
        return default
    if not minimum <= value <= maximum:
        problems.append(f"{name} must be between {minimum} and {maximum}, got {value}")
        return default
    return value


def _get_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    problems,
    minimum: float,
    maximum: float,
) -> float:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        problems.append(f"{name} must be a number, got {raw!r}")
        return default
    # float() accepts "nan", "inf" and "1e999"; none of them can be passed to
    # time.sleep() or to a range comparison in a meaningful way.
    if not math.isfinite(value):
        problems.append(f"{name} must be a finite number, got {raw!r}")
        return default
    if not minimum <= value <= maximum:
        problems.append(
            f"{name} must be between {minimum} and {maximum}, got {value}"
        )
        return default
    return value


def _parse_origins(raw: str, problems, allow_all: bool) -> Tuple[str, ...]:
    if not raw.strip():
        return ()
    origins = []
    for item in raw.split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        if origin == "*":
            if not allow_all:
                problems.append(
                    "ALLOWED_ORIGINS must not be '*' unless "
                    "ALLOW_INSECURE_DEFAULTS=1; list explicit origins instead"
                )
            else:
                origins.append("*")
            continue
        if not _ORIGIN_RE.match(origin):
            problems.append(
                f"ALLOWED_ORIGINS entry {origin!r} must look like "
                "https://app.example.com (no path, no wildcard)"
            )
            continue
        origins.append(origin)
    return tuple(dict.fromkeys(origins))


def _parse_hosts(raw: str, problems) -> Tuple[str, ...]:
    hosts = []
    for item in raw.split(","):
        host = item.strip().lower()
        if not host:
            continue
        if not _HOST_RE.match(host) or ".." in host:
            problems.append(
                f"BAILIAN_ALLOWED_HOSTS entry {host!r} is not a valid hostname"
            )
            continue
        hosts.append(host)
    return tuple(dict.fromkeys(hosts))


def provider_host_allowed(host: str, allowed_hosts: Tuple[str, ...]) -> bool:
    host = (host or "").lower()
    if not host:
        return False
    for entry in allowed_hosts:
        if entry.startswith("."):
            if host.endswith(entry) and host != entry[1:]:
                return True
        elif host == entry:
            return True
    return False


def _validate_provider_url(
    name: str, url: str, allowed_hosts: Tuple[str, ...], problems
) -> None:
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        parts.port
    except ValueError:
        problems.append(f"{name} is not a valid URL")
        return
    if parts.scheme != "https":
        problems.append(f"{name} must use https://")
        return
    if parts.port not in (None, 443):
        problems.append(f"{name} must use the standard HTTPS port")
        return
    if not provider_host_allowed(host, allowed_hosts):
        problems.append(
            f"{name} host {host!r} is not in BAILIAN_ALLOWED_HOSTS "
            f"({', '.join(allowed_hosts) or 'empty'})"
        )


def load_config(env: Optional[Mapping[str, str]] = None) -> Config:
    """Build and validate a :class:`Config` from environment variables."""
    e: Mapping[str, str] = env if env is not None else os.environ
    problems = []

    insecure = _get_bool(e, "ALLOW_INSECURE_DEFAULTS", False, problems)

    jwt_secret = _get(e, "JWT_SECRET", DEV_JWT_SECRET if insecure else "")
    admin_secret = _get(e, "ADMIN_SECRET", DEV_ADMIN_SECRET if insecure else "")
    bailian_key = _get(e, "BAILIAN_API_KEY", DEV_BAILIAN_KEY if insecure else "")
    db_user = _get(e, "DB_USER", "root" if insecure else "imagefactory")
    db_password = _get(e, "DB_PASSWORD", "")

    if not insecure:
        if not jwt_secret:
            problems.append("JWT_SECRET is required (at least 32 characters)")
        elif len(jwt_secret) < 32:
            problems.append("JWT_SECRET must be at least 32 characters")
        elif _looks_like_placeholder(jwt_secret):
            problems.append("JWT_SECRET still contains a placeholder value")
        if not admin_secret:
            problems.append("ADMIN_SECRET is required (at least 32 characters)")
        elif len(admin_secret) < 32:
            problems.append("ADMIN_SECRET must be at least 32 characters")
        elif _looks_like_placeholder(admin_secret):
            problems.append("ADMIN_SECRET still contains a placeholder value")
        if not bailian_key:
            problems.append("BAILIAN_API_KEY is required")
        elif _looks_like_placeholder(bailian_key):
            problems.append("BAILIAN_API_KEY still contains a placeholder value")
        if not db_password:
            problems.append("DB_PASSWORD is required")
        elif _looks_like_placeholder(db_password):
            problems.append("DB_PASSWORD still contains a placeholder value")
        if db_user == "root":
            problems.append("DB_USER must not be root; create a least-privilege user")
    if jwt_secret and admin_secret and jwt_secret == admin_secret:
        problems.append("ADMIN_SECRET must differ from JWT_SECRET")

    allowed_origins = _parse_origins(
        _get(e, "ALLOWED_ORIGINS", ""), problems, allow_all=insecure
    )

    log_level = _get(e, "LOG_LEVEL", "INFO").upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        problems.append("LOG_LEVEL must be DEBUG/INFO/WARNING/ERROR/CRITICAL")
        log_level = "INFO"

    archive_dir = e.get("IMAGE_ARCHIVE_DIR") or None
    public_base_url = _get(e, "PUBLIC_BASE_URL", "").rstrip("/")
    if public_base_url and not public_base_url.startswith(("http://", "https://")):
        problems.append("PUBLIC_BASE_URL must start with http:// or https://")
    if archive_dir and not public_base_url:
        problems.append(
            "PUBLIC_BASE_URL is required when IMAGE_ARCHIVE_DIR is set "
            "(it is used to build the public image URL)"
        )

    bailian_url = _get(e, "BAILIAN_URL", Config.bailian_url)
    bailian_query_url = _get(e, "BAILIAN_QUERY_URL", Config.bailian_query_url)
    bailian_allowed_hosts = _parse_hosts(
        _get(e, "BAILIAN_ALLOWED_HOSTS", "dashscope.aliyuncs.com"), problems
    )
    if not bailian_allowed_hosts:
        problems.append("BAILIAN_ALLOWED_HOSTS must not be empty")
    else:
        _validate_provider_url(
            "BAILIAN_URL", bailian_url, bailian_allowed_hosts, problems
        )
        _validate_provider_url(
            "BAILIAN_QUERY_URL", bailian_query_url, bailian_allowed_hosts, problems
        )

    cfg = Config(
        host=_get(e, "HOST", "127.0.0.1"),
        port=_get_int(e, "PORT", 8878, problems, 1, 65535),
        db_host=_get(e, "DB_HOST", "127.0.0.1"),
        db_port=_get_int(e, "DB_PORT", 3306, problems, 1, 65535),
        db_user=db_user,
        db_password=db_password,
        db_name=_get(e, "DB_NAME", "imagefactory"),
        db_connect_timeout=_get_int(e, "DB_CONNECT_TIMEOUT", 5, problems, 1, 60),
        db_connect_retries=_get_int(e, "DB_CONNECT_RETRIES", 1, problems, 1, 120),
        db_retry_delay=_get_float(
            e, "DB_RETRY_DELAY", 1.0, problems, 0.0, 60.0
        ),
        db_auto_migrate=_get_bool(e, "DB_AUTO_MIGRATE", True, problems),
        bailian_api_key=bailian_key,
        bailian_url=bailian_url,
        bailian_query_url=bailian_query_url,
        bailian_allowed_hosts=bailian_allowed_hosts,
        image_model=_get(e, "IMAGE_MODEL", Config.image_model),
        jwt_secret=jwt_secret,
        jwt_ttl_seconds=_get_int(e, "JWT_TTL_SECONDS", 86400, problems, 60, 30 * 86400),
        admin_secret=admin_secret,
        init_credits=_get_int(e, "INIT_CREDITS", 10, problems, 0, 1000),
        gen_cost=_get_int(e, "GEN_COST", 3, problems, 1, 1000),
        generate_limit_per_hour=_get_int(
            e, "GENERATE_LIMIT_PER_HOUR", 20, problems, 1, 10000
        ),
        register_limit_per_hour=_get_int(
            e, "REGISTER_LIMIT_PER_HOUR", 5, problems, 1, 1000
        ),
        login_max_failures=_get_int(e, "LOGIN_MAX_FAILURES", 5, problems, 1, 100),
        login_window_seconds=_get_int(
            e, "LOGIN_WINDOW_SECONDS", 900, problems, 60, 86400
        ),
        redeem_limit_per_hour=_get_int(
            e, "REDEEM_LIMIT_PER_HOUR", 10, problems, 1, 1000
        ),
        admin_max_failures=_get_int(e, "ADMIN_MAX_FAILURES", 5, problems, 1, 100),
        admin_window_seconds=_get_int(
            e, "ADMIN_WINDOW_SECONDS", 600, problems, 60, 86400
        ),
        task_timeout_seconds=_get_int(
            e, "TASK_TIMEOUT_SECONDS", 1800, problems, 60, 7 * 86400
        ),
        sweep_interval_seconds=_get_int(
            e, "SWEEP_INTERVAL_SECONDS", 60, problems, 10, 3600
        ),
        poll_limit_per_minute=_get_int(
            e, "POLL_LIMIT_PER_MINUTE", 120, problems, 1, 10000
        ),
        max_body_bytes=_get_int(
            e, "MAX_BODY_BYTES", 1_048_576, problems, 1024, 16 * 1024 * 1024
        ),
        max_workers=_get_int(e, "MAX_WORKERS", 32, problems, 1, 512),
        socket_timeout_seconds=_get_int(
            e, "SOCKET_TIMEOUT_SECONDS", 15, problems, 5, 300
        ),
        allowed_origins=allowed_origins,
        public_base_url=public_base_url,
        image_archive_dir=archive_dir,
        public_gallery=_get_bool(e, "PUBLIC_GALLERY", True, problems),
        trust_proxy=_get_bool(e, "TRUST_PROXY", False, problems),
        log_level=log_level,
        allow_insecure_defaults=insecure,
    )
    if problems:
        raise ConfigError(problems)
    return cfg
