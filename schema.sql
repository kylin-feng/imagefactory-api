-- Image Factory API schema (MySQL 8.0+, utf8mb4).
-- Apply with: mysql -u imagefactory -p imagefactory < schema.sql
-- The server also executes this file on startup (CREATE TABLE IF NOT EXISTS),
-- then verifies that every required table and column exists.

CREATE TABLE IF NOT EXISTS users (
    username      VARCHAR(64)  NOT NULL,
    code          CHAR(10)     NOT NULL,
    password_hash VARCHAR(100) NOT NULL,
    credits       INT          NOT NULL DEFAULT 0,
    token_version INT          NOT NULL DEFAULT 0,
    created_at    DATETIME     NOT NULL,
    PRIMARY KEY (username),
    UNIQUE KEY uq_users_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS activation_codes (
    code       VARCHAR(64) NOT NULL,
    credits    INT         NOT NULL,
    product    VARCHAR(32) NOT NULL DEFAULT 'imagefactory',
    used_by    VARCHAR(64) NULL,
    used_at    DATETIME    NULL,
    created_at DATETIME    NOT NULL,
    PRIMARY KEY (code),
    KEY idx_codes_used_by (used_by)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS recharge_log (
    id         BIGINT      NOT NULL AUTO_INCREMENT,
    code       VARCHAR(64) NOT NULL,
    username   VARCHAR(64) NOT NULL,
    credits    INT         NOT NULL,
    product    VARCHAR(32) NOT NULL,
    created_at DATETIME    NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_recharge_code (code),
    KEY idx_recharge_user (username, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Append-only credit ledger.  Every balance change writes exactly one row.
-- (task_id, reason) is unique so a refund can never be double-booked.
CREATE TABLE IF NOT EXISTS credits_log (
    id            BIGINT      NOT NULL AUTO_INCREMENT,
    username      VARCHAR(64) NOT NULL,
    delta         INT         NOT NULL,
    reason        VARCHAR(64) NOT NULL,
    balance_after INT         NOT NULL,
    product       VARCHAR(32) NULL,
    task_id       CHAR(32)    NULL,
    created_at    DATETIME    NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_ledger_task_reason (task_id, reason),
    KEY idx_ledger_user (username, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- One row per generation request.  status: charged -> succeeded | refunded.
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

CREATE TABLE IF NOT EXISTS imgf_gallery (
    id         BIGINT       NOT NULL AUTO_INCREMENT,
    username   VARCHAR(64)  NOT NULL,
    prompt     VARCHAR(800) NOT NULL,
    image_url  TEXT         NOT NULL,
    template   VARCHAR(64)  NULL,
    task_id    CHAR(32)     NULL,
    created_at DATETIME     NOT NULL,
    PRIMARY KEY (id),
    KEY idx_gallery_user (username, created_at),
    KEY idx_gallery_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;