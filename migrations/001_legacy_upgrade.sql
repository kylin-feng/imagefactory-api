-- Upgrade an existing legacy imagefactory / kylin_auth database to the schema
-- expected by this repository. Run it after a backup, with a DBA account:
--
--   mysql -u root -p imagefactory < migrations/001_legacy_upgrade.sql
--
-- Fresh installations should use schema.sql instead. This script assumes the
-- legacy tables users / activation_codes / recharge_log / credits_log /
-- imgf_gallery already exist.
--
-- The script is re-runnable. Every column and unique key is checked against
-- information_schema first and added only when missing (MySQL 8 has no
-- ADD COLUMN IF NOT EXISTS). No statement uses AFTER, so a missing neighbour
-- column can never break the migration. Identity columns that cannot be
-- invented (primary keys, usernames, password hashes) are checked up front and
-- abort with an explicit message; restore those from the backup or add them
-- manually, then re-run the whole script. Duplicate values for a unique key
-- are detected before the key is created and reported with the table/columns
-- so they can be cleaned up and the script re-run.

DROP PROCEDURE IF EXISTS imgf_add_column_if_missing;
DROP PROCEDURE IF EXISTS imgf_require_column;
DROP PROCEDURE IF EXISTS imgf_add_unique_if_missing;

DELIMITER //

CREATE PROCEDURE imgf_add_column_if_missing(
    IN p_table VARCHAR(64),
    IN p_column VARCHAR(64),
    IN p_definition VARCHAR(255)
)
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = DATABASE()
          AND table_name = p_table
          AND column_name = p_column
    ) THEN
        SET @imgf_ddl = CONCAT(
            'ALTER TABLE `', p_table, '` ADD COLUMN `', p_column, '` ', p_definition
        );
        PREPARE imgf_stmt FROM @imgf_ddl;
        EXECUTE imgf_stmt;
        DEALLOCATE PREPARE imgf_stmt;
    END IF;
END //

CREATE PROCEDURE imgf_require_column(
    IN p_table VARCHAR(64),
    IN p_column VARCHAR(64)
)
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = DATABASE()
          AND table_name = p_table
          AND column_name = p_column
    ) THEN
        SET @imgf_msg = CONCAT(
            'missing required column ', p_table, '.', p_column,
            '; restore it from backup or add it manually, then re-run'
        );
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = @imgf_msg;
    END IF;
END //

CREATE PROCEDURE imgf_add_unique_if_missing(
    IN p_table VARCHAR(64),
    IN p_index VARCHAR(64),
    IN p_columns VARCHAR(255),
    IN p_not_null_filter VARCHAR(255)
)
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.statistics
        WHERE table_schema = DATABASE()
          AND table_name = p_table
          AND index_name = p_index
    ) THEN
        SET @imgf_dup_sql = CONCAT(
            'SELECT COUNT(*) INTO @imgf_duplicates FROM (SELECT ',
            p_columns, ' FROM `', p_table, '` ', p_not_null_filter,
            ' GROUP BY ', p_columns, ' HAVING COUNT(*) > 1) AS imgf_dups'
        );
        PREPARE imgf_stmt FROM @imgf_dup_sql;
        EXECUTE imgf_stmt;
        DEALLOCATE PREPARE imgf_stmt;
        IF @imgf_duplicates > 0 THEN
            SET @imgf_msg = CONCAT(
                p_table, ' has duplicate ', p_columns,
                ' values; clean duplicates then re-run'
            );
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = @imgf_msg;
        END IF;
        SET @imgf_ddl = CONCAT(
            'ALTER TABLE `', p_table, '` ADD UNIQUE KEY `', p_index,
            '` (', p_columns, ')'
        );
        PREPARE imgf_stmt FROM @imgf_ddl;
        EXECUTE imgf_stmt;
        DEALLOCATE PREPARE imgf_stmt;
    END IF;
END //

DELIMITER ;

-- users ---------------------------------------------------------------------
CALL imgf_require_column('users', 'username');
CALL imgf_require_column('users', 'code');
CALL imgf_require_column('users', 'password_hash');
CALL imgf_add_column_if_missing('users', 'credits', 'INT NOT NULL DEFAULT 0');
CALL imgf_add_column_if_missing('users', 'token_version', 'INT NOT NULL DEFAULT 0');
CALL imgf_add_column_if_missing(
    'users', 'created_at', 'DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP'
);
CALL imgf_add_unique_if_missing(
    'users', 'uq_users_code', '`code`', 'WHERE `code` IS NOT NULL'
);

-- activation_codes ----------------------------------------------------------
CALL imgf_require_column('activation_codes', 'code');
CALL imgf_add_column_if_missing(
    'activation_codes', 'credits', 'INT NOT NULL DEFAULT 0'
);
CALL imgf_add_column_if_missing(
    'activation_codes', 'product',
    'VARCHAR(32) NOT NULL DEFAULT ''imagefactory'''
);
CALL imgf_add_column_if_missing(
    'activation_codes', 'used_by', 'VARCHAR(64) NULL'
);
CALL imgf_add_column_if_missing(
    'activation_codes', 'used_at', 'DATETIME NULL'
);
CALL imgf_add_column_if_missing(
    'activation_codes', 'created_at', 'DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP'
);

-- recharge_log --------------------------------------------------------------
CALL imgf_require_column('recharge_log', 'id');
CALL imgf_require_column('recharge_log', 'code');
CALL imgf_require_column('recharge_log', 'username');
CALL imgf_add_column_if_missing(
    'recharge_log', 'credits', 'INT NOT NULL DEFAULT 0'
);
CALL imgf_add_column_if_missing(
    'recharge_log', 'product',
    'VARCHAR(32) NOT NULL DEFAULT ''imagefactory'''
);
CALL imgf_add_column_if_missing(
    'recharge_log', 'created_at', 'DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP'
);
CALL imgf_add_unique_if_missing(
    'recharge_log', 'uq_recharge_code', '`code`', 'WHERE `code` IS NOT NULL'
);

-- credits_log ---------------------------------------------------------------
CALL imgf_require_column('credits_log', 'id');
CALL imgf_require_column('credits_log', 'username');
CALL imgf_require_column('credits_log', 'delta');
CALL imgf_require_column('credits_log', 'reason');
CALL imgf_require_column('credits_log', 'created_at');
CALL imgf_add_column_if_missing(
    'credits_log', 'balance_after', 'INT NOT NULL DEFAULT 0'
);
CALL imgf_add_column_if_missing(
    'credits_log', 'product', 'VARCHAR(32) NULL'
);
CALL imgf_add_column_if_missing(
    'credits_log', 'task_id', 'CHAR(32) NULL'
);
CALL imgf_add_unique_if_missing(
    'credits_log', 'uq_ledger_task_reason', '`task_id`, `reason`',
    'WHERE `task_id` IS NOT NULL'
);

-- imgf_gallery --------------------------------------------------------------
CALL imgf_require_column('imgf_gallery', 'id');
CALL imgf_require_column('imgf_gallery', 'username');
CALL imgf_require_column('imgf_gallery', 'prompt');
CALL imgf_require_column('imgf_gallery', 'image_url');
CALL imgf_add_column_if_missing(
    'imgf_gallery', 'template', 'VARCHAR(64) NULL'
);
CALL imgf_add_column_if_missing(
    'imgf_gallery', 'task_id', 'CHAR(32) NULL'
);
CALL imgf_add_column_if_missing(
    'imgf_gallery', 'created_at', 'DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP'
);

-- prompt is TEXT in old databases and VARCHAR(800) here. Clean NULL or
-- overlong values first; MySQL strict mode rejects them.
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

DROP PROCEDURE IF EXISTS imgf_add_column_if_missing;
DROP PROCEDURE IF EXISTS imgf_require_column;
DROP PROCEDURE IF EXISTS imgf_add_unique_if_missing;

-- Verify after applying:
--   python -c "from imagefactory.config import load_config; from imagefactory.store import MySqlStore; s=MySqlStore(load_config()); s.check_schema()"
-- Then start the service with DB_AUTO_MIGRATE=0.