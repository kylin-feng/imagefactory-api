
import pytest

from imagefactory.config import Config
from imagefactory.errors import SchemaError
from imagefactory.store import MySqlStore, REQUIRED_INDEXES, REQUIRED_SCHEMA


class FakeCursor:
    def __init__(self, tables, columns, indexes):
        self._tables = tables
        self._columns = columns
        self._indexes = indexes
        self._rows = []

    def execute(self, sql, params=None):
        if "information_schema.columns" in sql:
            self._rows = list(self._columns)
        elif "information_schema.statistics" in sql:
            self._rows = list(self._indexes)
        else:
            self._rows = []
        return 0

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.closed = False

    def cursor(self, *args, **kwargs):
        return self._cursor

    def close(self):
        self.closed = True


def make_store(columns, index_rows, db_name="imagefactory"):
    store = MySqlStore(Config(db_name=db_name))
    conn = FakeConn(FakeCursor(set(), columns, index_rows))
    store._connect = lambda autocommit=True: conn
    return store, conn


def full_schema_rows():
    columns = []
    for table, names in REQUIRED_SCHEMA.items():
        for name in names:
            columns.append((table, name))
    indexes = []
    for table, names in REQUIRED_INDEXES.items():
        for name in names:
            indexes.append((table, name))
    return columns, indexes


def test_check_schema_accepts_lowercase_and_uppercase_index_names():
    for case in (str.lower, str.upper):
        columns, indexes = full_schema_rows()
        store, conn = make_store(
            columns, [(table, case(name)) for table, name in indexes]
        )
        store.check_schema()
        assert conn.closed is True


def test_check_schema_reports_missing_unique_index():
    columns, indexes = full_schema_rows()
    indexes = [
        (table, name) for table, name in indexes if name != "uq_users_code"
    ]
    store, _ = make_store(columns, indexes)
    with pytest.raises(SchemaError) as exc:
        store.check_schema()
    assert "uq_users_code" in str(exc.value)


def test_check_schema_reports_missing_column():
    columns, indexes = full_schema_rows()
    columns = [
        (table, name)
        for table, name in columns
        if not (table == "users" and name == "token_version")
    ]
    store, _ = make_store(columns, indexes)
    with pytest.raises(SchemaError) as exc:
        store.check_schema()
    assert "token_version" in str(exc.value)


def test_ensure_schema_runs_check_schema(tmp_path, monkeypatch):
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE example (id INT);", encoding="utf-8")
    store = MySqlStore(Config(db_name="imagefactory"))
    conn = FakeConn(FakeCursor(set(), [], []))
    store._connect = lambda autocommit=True: conn
    called = []
    monkeypatch.setattr(store, "check_schema", lambda: called.append(True))

    store.ensure_schema(schema)
    assert called == [True]
    assert conn.closed is True


def test_ensure_schema_rejects_missing_file(tmp_path):
    store = MySqlStore(Config(db_name="imagefactory"))
    store._connect = lambda autocommit=True: FakeConn(FakeCursor(set(), [], []))
    with pytest.raises(SchemaError):
        store.ensure_schema(tmp_path / "missing.sql")
