"""MySQL implementation of the storage ports.

All SQL is parameterised.  DDL lives in ``schema.sql`` (single source of truth)
and is applied idempotently at startup; a schema check then verifies every
required table and column so a half-provisioned database fails fast instead of
failing at the first login.
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, List, Optional, Sequence

import pymysql
import pymysql.cursors

from .config import Config
from .errors import (
    ConflictError,
    DuplicateLedger,
    DuplicateTask,
    DuplicateUser,
    SchemaError,
)
from .models import CodeRecord, GalleryItem, TaskRecord, UserRecord
from .validation import PROVIDER_TASK_ID_RE

REQUIRED_SCHEMA = {
    "users": {
        "username",
        "code",
        "password_hash",
        "credits",
        "token_version",
        "created_at",
    },
    "activation_codes": {"code", "credits", "product", "used_by", "used_at", "created_at"},
    "recharge_log": {"id", "code", "username", "credits", "product", "created_at"},
    "credits_log": {
        "id",
        "username",
        "delta",
        "reason",
        "balance_after",
        "product",
        "task_id",
        "created_at",
    },
    "imgf_tasks": {
        "task_id",
        "username",
        "cost",
        "status",
        "provider_task_id",
        "prompt",
        "size",
        "template",
        "image_url",
        "failure_reason",
        "idempotency_key",
        "created_at",
        "updated_at",
    },
    "imgf_gallery": {
        "id",
        "username",
        "prompt",
        "image_url",
        "template",
        "task_id",
        "created_at",
    },
}

# Unique keys the application relies on for correctness (idempotency, one
# recharge per code, one refund per task).  A table created by an older version
# can have every column but miss these keys, so they are verified explicitly.
REQUIRED_INDEXES = {
    "users": {"PRIMARY", "uq_users_code"},
    "activation_codes": {"PRIMARY"},
    "recharge_log": {"PRIMARY", "uq_recharge_code"},
    "credits_log": {"PRIMARY", "uq_ledger_task_reason"},
    "imgf_tasks": {"PRIMARY", "uq_tasks_provider", "uq_tasks_idempotency"},
    "imgf_gallery": {"PRIMARY"},
}


def split_sql_statements(text: str) -> List[str]:
    """Split a ``.sql`` file into statements, dropping full-line comments."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        lines.append(line)
    return [statement.strip() for statement in "\n".join(lines).split(";") if statement.strip()]


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _to_task(row: dict) -> TaskRecord:
    return TaskRecord(
        task_id=row["task_id"],
        username=row["username"],
        cost=row["cost"],
        status=row["status"],
        prompt=row["prompt"],
        size=row["size"],
        template=row.get("template") or "",
        provider_task_id=row.get("provider_task_id"),
        image_url=row.get("image_url"),
        failure_reason=row.get("failure_reason"),
        idempotency_key=row.get("idempotency_key"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _to_user(row: dict) -> UserRecord:
    return UserRecord(
        username=row["username"],
        password_hash=row["password_hash"],
        credits=int(row["credits"]),
        token_version=int(row.get("token_version") or 0),
        code=row.get("code") or "",
    )


def _to_gallery(row: dict) -> GalleryItem:
    return GalleryItem(
        id=int(row["id"]),
        username=row["username"],
        prompt=row["prompt"],
        image_url=row["image_url"],
        template=row.get("template") or "",
        task_id=row.get("task_id"),
        created_at=row["created_at"],
    )


class MySqlTx:
    def __init__(self, cur) -> None:
        self._cur = cur

    # ── users ────────────────────────────────────────────────────────────────
    def get_user(self, username: str, for_update: bool = False) -> Optional[UserRecord]:
        sql = (
            "SELECT username,password_hash,credits,token_version,code "
            "FROM users WHERE username=%s"
        )
        if for_update:
            sql += " FOR UPDATE"
        self._cur.execute(sql, (username,))
        row = self._cur.fetchone()
        return _to_user(row) if row else None

    def insert_user(
        self, username: str, user_code: str, password_hash: str, credits: int
    ) -> None:
        try:
            self._cur.execute(
                "INSERT INTO users (username, code, password_hash, credits, "
                "token_version, created_at) VALUES (%s,%s,%s,%s,%s,UTC_TIMESTAMP())",
                (username, user_code, password_hash, credits, 0),
            )
        except pymysql.err.IntegrityError as exc:
            if exc.args and exc.args[0] == 1062:
                raise DuplicateUser() from None
            raise

    def add_credits(self, username: str, delta: int) -> Optional[int]:
        rows = self._cur.execute(
            "UPDATE users SET credits=credits+%s WHERE username=%s",
            (delta, username),
        )
        if not rows:
            return None
        self._cur.execute(
            "SELECT credits FROM users WHERE username=%s FOR UPDATE", (username,)
        )
        row = self._cur.fetchone()
        return int(row["credits"]) if row else None

    def deduct_credits(self, username: str, amount: int) -> Optional[int]:
        rows = self._cur.execute(
            "UPDATE users SET credits=credits-%s WHERE username=%s AND credits>=%s",
            (amount, username, amount),
        )
        if not rows:
            return None
        self._cur.execute(
            "SELECT credits FROM users WHERE username=%s FOR UPDATE", (username,)
        )
        row = self._cur.fetchone()
        return int(row["credits"]) if row else None

    def insert_ledger(
        self,
        username: str,
        delta: int,
        reason: str,
        balance_after: int,
        *,
        product: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> None:
        try:
            self._cur.execute(
                "INSERT INTO credits_log (username,delta,reason,balance_after,"
                "product,task_id,created_at) VALUES (%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP())",
                (username, delta, reason, balance_after, product, task_id),
            )
        except pymysql.err.IntegrityError as exc:
            if exc.args and exc.args[0] == 1062:
                raise DuplicateLedger() from None
            raise

    # ── activation codes ─────────────────────────────────────────────────────
    def get_code(self, code: str, for_update: bool = False) -> Optional[CodeRecord]:
        sql = (
            "SELECT code,credits,product,used_by FROM activation_codes WHERE code=%s"
        )
        if for_update:
            sql += " FOR UPDATE"
        self._cur.execute(sql, (code,))
        row = self._cur.fetchone()
        if not row:
            return None
        return CodeRecord(
            code=row["code"],
            credits=int(row["credits"]),
            product=row["product"],
            used_by=row.get("used_by"),
        )

    def claim_code(self, code: str, username: str) -> bool:
        rows = self._cur.execute(
            "UPDATE activation_codes SET used_by=%s, used_at=UTC_TIMESTAMP() "
            "WHERE code=%s AND used_by IS NULL",
            (username, code),
        )
        return rows == 1

    def insert_recharge(
        self, code: str, username: str, credits: int, product: str
    ) -> None:
        try:
            self._cur.execute(
                "INSERT INTO recharge_log (code,username,credits,product,created_at) "
                "VALUES (%s,%s,%s,%s,UTC_TIMESTAMP())",
                (code, username, credits, product),
            )
        except pymysql.err.IntegrityError as exc:
            if exc.args and exc.args[0] == 1062:
                raise ConflictError("充值记录重复") from None
            raise

    def insert_codes(self, credits: int, batch: int) -> List[str]:
        codes = []
        for _ in range(batch):
            code = uuid.uuid4().hex[:12].upper()
            self._cur.execute(
                "INSERT INTO activation_codes (code,credits,product,created_at) "
                "VALUES (%s,%s,%s,UTC_TIMESTAMP())",
                (code, credits, "imagefactory"),
            )
            codes.append(code)
        return codes

    # ── generation tasks ─────────────────────────────────────────────────────
    def insert_task(self, task: TaskRecord) -> None:
        try:
            self._cur.execute(
                "INSERT INTO imgf_tasks (task_id,username,cost,status,provider_task_id,"
                "prompt,size,template,image_url,failure_reason,idempotency_key,"
                "created_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    task.task_id,
                    task.username,
                    task.cost,
                    task.status,
                    task.provider_task_id,
                    task.prompt,
                    task.size,
                    task.template,
                    task.image_url,
                    task.failure_reason,
                    task.idempotency_key,
                    _naive_utc(task.created_at),
                    _naive_utc(task.updated_at),
                ),
            )
        except pymysql.err.IntegrityError as exc:
            if exc.args and exc.args[0] == 1062:
                raise DuplicateTask() from None
            raise

    def get_task(self, task_id: str, for_update: bool = False) -> Optional[TaskRecord]:
        sql = "SELECT * FROM imgf_tasks WHERE task_id=%s"
        if for_update:
            sql += " FOR UPDATE"
        self._cur.execute(sql, (task_id,))
        row = self._cur.fetchone()
        return _to_task(row) if row else None

    def get_task_by_idempotency(
        self, username: str, key: str
    ) -> Optional[TaskRecord]:
        self._cur.execute(
            "SELECT * FROM imgf_tasks WHERE username=%s AND idempotency_key=%s",
            (username, key),
        )
        row = self._cur.fetchone()
        return _to_task(row) if row else None

    def set_provider_task_id(self, task_id: str, provider_task_id: str) -> bool:
        if not PROVIDER_TASK_ID_RE.match(provider_task_id):
            raise ConflictError("provider task id 非法")
        try:
            rows = self._cur.execute(
                "UPDATE imgf_tasks SET provider_task_id=%s, updated_at=UTC_TIMESTAMP() "
                "WHERE task_id=%s AND status='charged'",
                (provider_task_id, task_id),
            )
        except pymysql.err.IntegrityError as exc:
            if exc.args and exc.args[0] == 1062:
                raise DuplicateTask() from None
            raise
        return rows == 1

    def transition_task(
        self,
        task_id: str,
        from_statuses: Sequence[str],
        to_status: str,
        *,
        image_url: Optional[str] = None,
        failure_reason: Optional[str] = None,
    ) -> bool:
        statuses = list(from_statuses)
        if not statuses:
            return False
        placeholders = ",".join(["%s"] * len(statuses))
        rows = self._cur.execute(
            "UPDATE imgf_tasks SET status=%s, "
            "image_url=COALESCE(%s,image_url), "
            "failure_reason=COALESCE(%s,failure_reason), "
            "updated_at=UTC_TIMESTAMP() "
            f"WHERE task_id=%s AND status IN ({placeholders})",
            (to_status, image_url, failure_reason, task_id, *statuses),
        )
        return rows == 1

    def list_stale_charged(
        self, cutoff: datetime, limit: int = 50
    ) -> List[TaskRecord]:
        self._cur.execute(
            "SELECT * FROM imgf_tasks WHERE status='charged' AND created_at<=%s "
            "ORDER BY created_at ASC LIMIT %s",
            (_naive_utc(cutoff), limit),
        )
        return [_to_task(row) for row in self._cur.fetchall()]

    # ── gallery ──────────────────────────────────────────────────────────────
    def list_gallery(
        self, limit: int, offset: int, username: Optional[str] = None
    ) -> List[GalleryItem]:
        columns = "id,username,prompt,image_url,template,task_id,created_at"
        if username:
            self._cur.execute(
                f"SELECT {columns} FROM imgf_gallery WHERE username=%s "
                "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
                (username, limit, offset),
            )
        else:
            self._cur.execute(
                f"SELECT {columns} FROM imgf_gallery "
                "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
                (limit, offset),
            )
        return [_to_gallery(row) for row in self._cur.fetchall()]

    def get_gallery(self, gallery_id: int) -> Optional[GalleryItem]:
        self._cur.execute(
            "SELECT id,username,prompt,image_url,template,task_id,created_at "
            "FROM imgf_gallery WHERE id=%s",
            (gallery_id,),
        )
        row = self._cur.fetchone()
        return _to_gallery(row) if row else None

    def insert_gallery(
        self,
        username: str,
        prompt: str,
        image_url: str,
        template: str,
        task_id: str,
    ) -> int:
        self._cur.execute(
            "INSERT INTO imgf_gallery (username,prompt,image_url,template,task_id,"
            "created_at) VALUES (%s,%s,%s,%s,%s,UTC_TIMESTAMP())",
            (username, prompt, image_url, template, task_id),
        )
        return int(self._cur.lastrowid)

    def delete_gallery(self, gallery_id: int, username: str) -> bool:
        rows = self._cur.execute(
            "DELETE FROM imgf_gallery WHERE id=%s AND username=%s",
            (gallery_id, username),
        )
        return rows == 1


class MySqlStore:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._params = dict(
            host=config.db_host,
            port=config.db_port,
            user=config.db_user,
            password=config.db_password,
            database=config.db_name,
            charset="utf8mb4",
            connect_timeout=config.db_connect_timeout,
            read_timeout=30,
            write_timeout=30,
            autocommit=True,
        )

    def _connect(self, autocommit: bool = True):
        params = dict(self._params)
        params["autocommit"] = autocommit
        return pymysql.connect(**params)

    @contextmanager
    def transaction(self) -> Iterator[MySqlTx]:
        conn = self._connect(autocommit=False)
        try:
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                yield MySqlTx(cur)
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:  # pragma: no cover - rollback best effort
                pass
            raise
        finally:
            conn.close()

    def get_user(self, username: str) -> Optional[UserRecord]:
        conn = self._connect(autocommit=True)
        try:
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                cur.execute(
                    "SELECT username,password_hash,credits,token_version,code "
                    "FROM users WHERE username=%s",
                    (username,),
                )
                row = cur.fetchone()
                return _to_user(row) if row else None
        finally:
            conn.close()

    def list_gallery(
        self, limit: int, offset: int, username: Optional[str] = None
    ) -> List[GalleryItem]:
        with self.transaction() as tx:
            return tx.list_gallery(limit, offset, username)

    def get_gallery(self, gallery_id: int) -> Optional[GalleryItem]:
        with self.transaction() as tx:
            return tx.get_gallery(gallery_id)

    def ping(self) -> bool:
        conn = self._connect(autocommit=True)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                return cur.fetchone()[0] == 1
        finally:
            conn.close()

    # ── schema management ────────────────────────────────────────────────────
    @staticmethod
    def default_schema_path() -> Path:
        return Path(__file__).resolve().parent.parent / "schema.sql"

    def ensure_schema(self, schema_path: Optional[os.PathLike] = None) -> None:
        path = Path(schema_path) if schema_path else self.default_schema_path()
        if not path.is_file():
            raise SchemaError(
                f"schema file not found: {path}. Run from the repository root or "
                "set the working directory so schema.sql is available."
            )
        statements = split_sql_statements(path.read_text(encoding="utf-8"))
        conn = self._connect(autocommit=True)
        try:
            with conn.cursor() as cur:
                for statement in statements:
                    try:
                        cur.execute(statement)
                    except pymysql.err.MySQLError as exc:
                        raise SchemaError(
                            f"failed to apply schema statement: {exc}"
                        ) from exc
        finally:
            conn.close()
        self.check_schema()

    def check_schema(self) -> None:
        conn = self._connect(autocommit=True)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT table_name AS table_name, column_name AS column_name "
                    "FROM information_schema.columns WHERE table_schema=%s",
                    (self._config.db_name,),
                )
                present = {}
                for table, column in cur.fetchall():
                    present.setdefault(table.lower(), set()).add(column.lower())
                cur.execute(
                    "SELECT table_name AS table_name, index_name AS index_name "
                    "FROM information_schema.statistics WHERE table_schema=%s",
                    (self._config.db_name,),
                )
                indexes = {}
                for table, index_name in cur.fetchall():
                    indexes.setdefault(table.lower(), set()).add(
                        index_name.upper()
                    )
        finally:
            conn.close()
        problems = []
        for table, columns in REQUIRED_SCHEMA.items():
            if table not in present:
                problems.append(f"missing table {table}")
                continue
            missing = sorted(columns - present[table])
            if missing:
                problems.append(f"table {table} missing columns: {', '.join(missing)}")
        for table, required in REQUIRED_INDEXES.items():
            if table not in indexes:
                problems.append(f"missing indexes for table {table}")
                continue
            required_by_upper = {name.upper(): name for name in required}
            missing_keys = set(required_by_upper) - indexes[table]
            missing = sorted(required_by_upper[key] for key in missing_keys)
            if missing:
                problems.append(
                    f"table {table} missing unique keys/indexes: {', '.join(missing)}"
                )
        if problems:
            raise SchemaError(
                "database schema is incomplete: "
                + "; ".join(problems)
                + ". Apply schema.sql for a fresh database, "
                "migrations/001_legacy_upgrade.sql for a legacy database, "
                "or restart with DB_AUTO_MIGRATE=1."
            )
