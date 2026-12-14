import re
from datetime import datetime, timezone
from pathlib import Path

from imagefactory.config import Config
from imagefactory.store import (
    REQUIRED_INDEXES,
    REQUIRED_SCHEMA,
    MySqlStore,
    _naive_utc,
    split_sql_statements,
)

ROOT = Path(__file__).resolve().parent.parent


def test_split_sql_statements_skips_comments_and_empty_parts():
    sql = """
    -- a comment
    CREATE TABLE a (id INT);

    -- another comment
    CREATE TABLE b (id INT);
    """
    statements = split_sql_statements(sql)
    assert statements == [
        "CREATE TABLE a (id INT)",
        "CREATE TABLE b (id INT)",
    ]


def test_schema_sql_covers_every_required_table_and_column():
    text = (ROOT / "schema.sql").read_text(encoding="utf-8")
    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", text))
    assert set(REQUIRED_SCHEMA) <= tables

    blocks = {}
    for match in re.finditer(
        r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.*?)\)\s*ENGINE",
        text,
        re.DOTALL,
    ):
        blocks[match.group(1)] = match.group(2)

    for table, columns in REQUIRED_SCHEMA.items():
        block = blocks[table]
        for column in columns:
            assert re.search(rf"\b{re.escape(column)}\b", block), (table, column)


def test_schema_sql_declares_required_unique_keys():
    text = (ROOT / "schema.sql").read_text(encoding="utf-8")
    for table, indexes in REQUIRED_INDEXES.items():
        for index in indexes:
            if index == "PRIMARY":
                assert re.search(r"PRIMARY KEY", text, re.IGNORECASE), (table, index)
            else:
                assert index in text, (table, index)


def test_schema_has_generation_task_table():
    text = (ROOT / "schema.sql").read_text(encoding="utf-8")
    assert "provider_task_id" in text
    assert "status" in text
    assert "idempotency_key" in text


def test_default_schema_path_exists():
    assert MySqlStore.default_schema_path().is_file()


def test_naive_utc_normalisation():
    aware = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    naive = datetime(2026, 1, 1, 12, 0)
    assert _naive_utc(aware) == naive
    assert _naive_utc(naive) == naive


def test_store_builds_connection_parameters_from_config():
    config = Config(
        db_host="db.internal",
        db_port=3307,
        db_user="imagefactory",
        db_password="secret",
        db_name="images",
        db_connect_timeout=7,
    )
    store = MySqlStore(config)
    assert store._params["host"] == "db.internal"
    assert store._params["port"] == 3307
    assert store._params["database"] == "images"
    assert store._params["connect_timeout"] == 7
    assert store._params["autocommit"] is True
