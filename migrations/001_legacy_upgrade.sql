-- Upgrade an existing legacy imagefactory / kylin_auth database to the schema
-- expected by this repository. Run once, after a backup, with a DBA account:
--
--   mysql -u root -p imagefactory < migrations/001_legacy_upgrade.sql
--
-- Fresh installations should use schema.sql instead. This script assumes the
-- legacy tables users / activation_codes / recharge_log / credits_log /
-- imgf_gallery already exist. Statements are intentionally explicit (MySQL 8
-- does not support ADD COLUMN IF NOT EXISTS); if a statement reports
-- "Duplicate column/key", that part was already migrated and can be skipped.

ALTER TABLE users
    ADD COLUMN token_version INT NOT NULL DEFAULT 0 AFTER credits;

-- Fails if legacy users.code values are duplicated or NULL; deduplicate first.
ALTER TABLE users
    ADD UNIQUE KEY uq_users_code (code);

ALTER TABLE credits_log
    ADD COLUMN task_id CHAR(32) NULL AFTER product;

ALTER TABLE credits_log
    ADD UNIQUE KEY uq_ledger_task_reason (task_id, reason);

ALTER TABLE recharge_log
    ADD UNIQUE KEY uq_recharge_code (code);

ALTER TABLE imgf_gallery
    ADD COLUMN task_id CHAR(32) NULL AFTER template;

ALTER TABLE imgf_gallery
    MODIFY COLUMN prompt VARCHAR(800) NOT NULL;

CREATE TABLE IF NOT EXISTS imgf_tasks (
    task_id           CHAR(32)     NOT NULL,
    username          VARCHAR(64)  NOT NULL,
    cost              INT          NOT NULL,
    status            VARCHAR(16)  NOT NULL,
    provider_task_id  VARCHAR(128) NULL,
    prompt            TEXT         NOT NULL,
    size              VARCHAR(16)  NOT NULL,
    template          VARCHAR(64)  NULL,
    image_url         TEXT         NULL,
    failure_reason    VARCHAR(64)  NULL,
    idempotency_key   VARCHAR(64)  NULL,
    created_at        DATETIME     NOT NULL,
    updated_at        DATETIME     NOT NULL,
    PRIMARY KEY (task_id),
    UNIQUE KEY uq_tasks_provider (provider_task_id),
    UNIQUE KEY uq_tasks_idempotency (username, idempotency_key),
    KEY idx_tasks_status_created (status, created_at),
    KEY idx_tasks_user (username, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Verify after applying:
--   python -c "from imagefactory.config import load_config; from imagefactory.store import MySqlStore; s=MySqlStore(load_config()); s.check_schema()"
-- Then start the service with DB_AUTO_MIGRATE=0.