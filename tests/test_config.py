from pathlib import Path

import pytest

from imagefactory.config import (
    DEV_ADMIN_SECRET,
    DEV_JWT_SECRET,
    ConfigError,
    load_config,
    load_dotenv,
)

ROOT = Path(__file__).resolve().parent.parent

SECURE_ENV = {
    "JWT_SECRET": "j" * 32,
    "ADMIN_SECRET": "a" * 32,
    "BAILIAN_API_KEY": "test-key",
    "DB_PASSWORD": "db-password",
    "DB_USER": "imagefactory",
}


def test_secure_config_loads_with_defaults():
    cfg = load_config(SECURE_ENV)
    assert cfg.jwt_secret == "j" * 32
    assert cfg.init_credits == 10
    assert cfg.gen_cost == 3
    assert cfg.generate_limit_per_hour == 20
    assert cfg.public_gallery is True
    assert cfg.allow_insecure_defaults is False


def test_missing_secrets_are_all_reported():
    with pytest.raises(ConfigError) as exc:
        load_config({})
    message = str(exc.value)
    for name in ("JWT_SECRET", "ADMIN_SECRET", "BAILIAN_API_KEY", "DB_PASSWORD"):
        assert name in message


def test_short_secrets_are_rejected():
    env = dict(SECURE_ENV, JWT_SECRET="short", ADMIN_SECRET="also-short")
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    assert "JWT_SECRET must be at least 32" in str(exc.value)
    assert "ADMIN_SECRET must be at least 32" in str(exc.value)


def test_admin_and_jwt_secrets_must_differ():
    env = dict(SECURE_ENV, ADMIN_SECRET=SECURE_ENV["JWT_SECRET"])
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    assert "must differ" in str(exc.value)


def test_root_database_user_is_rejected_in_secure_mode():
    env = dict(SECURE_ENV, DB_USER="root")
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    assert "must not be root" in str(exc.value)


def test_insecure_defaults_are_opt_in():
    cfg = load_config({"ALLOW_INSECURE_DEFAULTS": "1"})
    assert cfg.allow_insecure_defaults is True
    assert cfg.jwt_secret == DEV_JWT_SECRET
    assert cfg.admin_secret == DEV_ADMIN_SECRET
    assert cfg.bailian_api_key == ""
    assert cfg.db_user == "root"


def test_invalid_port_reports_problem_instead_of_crashing():
    env = dict(SECURE_ENV, DB_PORT="not-a-number", PORT="70000")
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    message = str(exc.value)
    assert "DB_PORT must be an integer" in message
    assert "PORT must be between 1 and 65535" in message


def test_invalid_retry_delay_is_reported():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, DB_RETRY_DELAY="soon"))
    assert "DB_RETRY_DELAY must be a number" in str(exc.value)


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "Infinity", "1e999"])
def test_non_finite_retry_delay_is_rejected(raw):
    # float() accepts these spellings; time.sleep() would raise ValueError for
    # nan and overflow for inf, so the config loader must fail closed instead.
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, DB_RETRY_DELAY=raw))
    assert "DB_RETRY_DELAY must be a finite number" in str(exc.value)


def test_retry_delay_range_is_enforced():
    assert load_config(dict(SECURE_ENV, DB_RETRY_DELAY="0")).db_retry_delay == 0
    assert load_config(dict(SECURE_ENV, DB_RETRY_DELAY="2.5")).db_retry_delay == 2.5
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, DB_RETRY_DELAY="60.1"))
    assert "DB_RETRY_DELAY must be between 0.0 and 60.0" in str(exc.value)


def test_invalid_boolean_is_reported():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, PUBLIC_GALLERY="maybe"))
    assert "PUBLIC_GALLERY must be a boolean" in str(exc.value)


def test_wildcard_cors_requires_insecure_mode():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, ALLOWED_ORIGINS="*"))
    assert "must not be '*'" in str(exc.value)

    cfg = load_config(
        {"ALLOW_INSECURE_DEFAULTS": "1", "ALLOWED_ORIGINS": "*,https://a.example"}
    )
    assert cfg.cors_allow_all is True


def test_allowed_origins_are_normalised_and_validated():
    cfg = load_config(
        dict(
            SECURE_ENV,
            ALLOWED_ORIGINS="https://app.example.com/, http://localhost:5173,"
            "https://app.example.com",
        )
    )
    assert cfg.allowed_origins == ("https://app.example.com", "http://localhost:5173")

    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, ALLOWED_ORIGINS="https://app.example.com/path"))
    assert "ALLOWED_ORIGINS entry" in str(exc.value)


def test_invalid_log_level_is_rejected():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, LOG_LEVEL="LOUD"))
    assert "LOG_LEVEL" in str(exc.value)


def test_archive_requires_public_base_url():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, IMAGE_ARCHIVE_DIR="/tmp/images"))
    assert "PUBLIC_BASE_URL is required" in str(exc.value)


def test_public_base_url_must_be_absolute():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, PUBLIC_BASE_URL="/relative"))
    assert "PUBLIC_BASE_URL must start with" in str(exc.value)


def test_numeric_ranges_are_enforced():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, GEN_COST="0", INIT_CREDITS="99999"))
    message = str(exc.value)
    assert "GEN_COST must be between 1 and 1000" in message
    assert "INIT_CREDITS must be between 0 and 1000" in message


def test_example_env_is_fail_closed(tmp_path):
    example = tmp_path / ".env"
    example.write_bytes((ROOT / ".env.example").read_bytes())
    env = {}
    load_dotenv(example, env)
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    message = str(exc.value)
    assert "JWT_SECRET" in message
    assert "ADMIN_SECRET" in message
    assert "BAILIAN_API_KEY" in message
    assert "DB_PASSWORD" in message


def test_placeholder_secrets_are_rejected():
    env = dict(
        SECURE_ENV,
        JWT_SECRET="replace-with-a-random-string-at-least-32-chars",
        ADMIN_SECRET="your-admin-secret-that-is-long-enough-123",
        DB_PASSWORD="changeme-database-password",
    )
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    message = str(exc.value)
    assert "placeholder" in message
    assert "JWT_SECRET" in message
    assert "ADMIN_SECRET" in message
    assert "DB_PASSWORD" in message


def test_database_auto_migrate_can_be_disabled():
    cfg = load_config(dict(SECURE_ENV, DB_AUTO_MIGRATE="0"))
    assert cfg.db_auto_migrate is False
    assert load_config(SECURE_ENV).db_auto_migrate is True


def test_provider_urls_must_be_https_and_allowlisted():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, BAILIAN_URL="http://dashscope.aliyuncs.com/x"))
    assert "BAILIAN_URL must use https://" in str(exc.value)

    with pytest.raises(ConfigError) as exc:
        load_config(dict(SECURE_ENV, BAILIAN_URL="https://evil.example/x"))
    assert "BAILIAN_ALLOWED_HOSTS" in str(exc.value)

    cfg = load_config(
        dict(
            SECURE_ENV,
            BAILIAN_URL="https://proxy.internal/create",
            BAILIAN_QUERY_URL="https://proxy.internal/tasks/",
            BAILIAN_ALLOWED_HOSTS="proxy.internal",
        )
    )
    assert cfg.bailian_allowed_hosts == ("proxy.internal",)


def test_dotenv_reads_values_without_overriding(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# comment\n"
        "JWT_SECRET=from-file\n"
        "export DB_NAME='quoted-db'\n"
        'QUOTED="two words"\n'
        "\n",
        encoding="utf-8",
    )
    env = {"JWT_SECRET": "from-env"}
    assert load_dotenv(path, env) is True
    assert env["JWT_SECRET"] == "from-env"
    assert env["DB_NAME"] == "quoted-db"
    assert env["QUOTED"] == "two words"


def test_dotenv_last_value_wins_but_process_env_is_absolute(tmp_path):
    path = tmp_path / ".env"
    path.write_text("JWT_SECRET=\nJWT_SECRET=real-secret\n", encoding="utf-8")
    env = {}
    load_dotenv(path, env)
    assert env["JWT_SECRET"] == "real-secret"

    existing = {"JWT_SECRET": "from-process"}
    load_dotenv(path, existing)
    assert existing["JWT_SECRET"] == "from-process"


def test_dotenv_missing_file_returns_false(tmp_path):
    assert load_dotenv(tmp_path / "missing.env", {}) is False


def test_dotenv_rejects_malformed_lines(tmp_path):
    path = tmp_path / ".env"
    path.write_text("NOT_A_PAIR\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_dotenv(path, {})
    assert "expected KEY=value" in str(exc.value)


def test_dotenv_rejects_invalid_names(tmp_path):
    path = tmp_path / ".env"
    path.write_text("bad-name=value\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_dotenv(path, {})
    assert "invalid variable name" in str(exc.value)
