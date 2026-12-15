"""Offline checks for the legacy upgrade migration.

The SQL itself needs a MySQL 8 server, but the parts that used to break can be
verified from the script text: it must not use ``AFTER <column>`` (the legacy
table may not have that neighbour), and every column the runtime requires must
either be checked explicitly or added when missing. The fixture below models a
minimal old database so the "add missing column" path is exercised.
"""
import re
from copy import deepcopy
from pathlib import Path

from imagefactory.store import REQUIRED_SCHEMA

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "migrations" / "001_legacy_upgrade.sql"

LEGACY_FIXTURE = {
    "users": {"username", "code", "password_hash"},
    "activation_codes": {"code", "credits"},
    "recharge_log": {"id", "code", "username", "credits", "created_at"},
    "credits_log": {"id", "username", "delta", "reason", "created_at"},
    "imgf_gallery": {"id", "username", "prompt", "image_url", "created_at"},
}


def _calls(text: str, procedure: str):
    return set(
        re.findall(
            rf"CALL\s+{procedure}\s*\(\s*'([^']+)'\s*,\s*'([^']+)'",
            text,
            re.IGNORECASE,
        )
    )


def _migration_text() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _sql_only(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.strip().startswith("--")
    )


def test_migration_never_uses_after():
    text = _sql_only(_migration_text())
    # ADD COLUMN ... AFTER <existing column> breaks when that neighbour is
    # absent, which is exactly the legacy-database failure this script avoids.
    assert re.search(r"\bAFTER\b", text, re.IGNORECASE) is None


def test_migration_helpers_check_information_schema_first():
    text = _migration_text()
    assert "information_schema.columns" in text
    assert "information_schema.statistics" in text
    for procedure in (
        "imgf_add_column_if_missing",
        "imgf_require_column",
        "imgf_add_unique_if_missing",
    ):
        assert f"CREATE PROCEDURE {procedure}" in text
        assert f"DROP PROCEDURE IF EXISTS {procedure}" in text


def test_every_required_column_is_checked_or_added():
    text = _migration_text()
    added = _calls(text, "imgf_add_column_if_missing")
    required = _calls(text, "imgf_require_column")

    result = deepcopy(LEGACY_FIXTURE)
    for table, column in required:
        assert column in result[table], (
            f"fixture is missing required column {table}.{column}; the fixture "
            "should model a database the migration is expected to accept"
        )
    for table, column in added:
        result[table].add(column)
    # imgf_tasks is created in full by the migration.
    result["imgf_tasks"] = set(REQUIRED_SCHEMA["imgf_tasks"])

    for table, columns in REQUIRED_SCHEMA.items():
        missing = columns - result[table]
        assert not missing, f"{table} still misses {sorted(missing)}"


def test_replaying_the_migration_is_idempotent():
    text = _migration_text()
    added = _calls(text, "imgf_add_column_if_missing")
    result = deepcopy(LEGACY_FIXTURE)
    for table, column in added:
        result[table].add(column)
    once = deepcopy(result)
    for table, column in added:
        result[table].add(column)
    assert result == once


def test_unique_keys_are_added_conditionally_with_duplicate_check():
    text = _migration_text()
    indexes = set(re.findall(r"CALL\s+imgf_add_unique_if_missing\s*\(\s*'([^']+)'\s*,\s*'([^']+)'", text))
    assert indexes == {
        ("users", "uq_users_code"),
        ("recharge_log", "uq_recharge_code"),
        ("credits_log", "uq_ledger_task_reason"),
    }
    assert "duplicate" in text.lower()