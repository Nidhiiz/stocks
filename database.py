
import os
from urllib.parse import quote_plus
from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from dotenv import load_dotenv
from sqlalchemy import text as _text
from sqlalchemy import text

load_dotenv()

DB_USER = os.getenv("DB_USER", "root")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_PORT = os.getenv("DB_PORT", "3306")
DB_NAME = os.getenv("DB_NAME", "trading_db")

# Encode password for safe use in URLs
DB_PASSWORD_ENCODED = quote_plus(str(DB_PASSWORD or ""))

# --- Ensure the database exists ---
def _ensure_database():
    test_url = f"mysql+pymysql://{DB_USER}:{DB_PASSWORD_ENCODED}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    try:
        eng_test = create_engine(test_url, echo=False)
        with eng_test.connect():
            return
    except Exception:
        pass

    url = f"mysql+pymysql://{DB_USER}:{DB_PASSWORD_ENCODED}@{DB_HOST}:{DB_PORT}"
    try:
        eng = create_engine(url, echo=False)
        with eng.connect() as conn:
            conn.execute(_text(f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}`"))
        print(f"[DB] Database `{DB_NAME}` ensured.")
    except Exception as e:
        print(f"[DB] Could not create database: {e}")

_ensure_database()

DATABASE_URL = f"mysql+pymysql://{DB_USER}:{DB_PASSWORD_ENCODED}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

engine = create_engine(
    DATABASE_URL,
    echo=False,
    pool_size=20,
    max_overflow=10,
    pool_recycle=1800,
    pool_pre_ping=True,
    pool_timeout=30,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# --- Raw connection for legacy code ---
def get_connection():
    """Return a raw MySQL connection (autocommit off)."""
    return engine.connect()

# --- Migration helper ---
def run_sql(sql: str, params=None):
    """Execute a SQL statement with proper MySQL placeholders."""
    with engine.connect() as conn:
        if params:
            conn.execute(text(sql), params)
        else:
            conn.execute(text(sql))
        conn.commit()

def _ensure_file_content_is_longblob():
    """
    Change file_content to LONGBLOB if it's currently a string type.
    ADD COLUMN won't work if column already exists -- use MODIFY instead.
    """
    try:
        with engine.connect() as conn:
            # Try ADD first (for fresh DBs without the column)
            try:
                conn.execute(_text(
                    "ALTER TABLE processed_files ADD COLUMN file_content LONGBLOB"
                ))
                conn.commit()
                print("[Migration] Added file_content LONGBLOB column")
            except Exception:
                # Column already exists -- change its type to LONGBLOB
                conn.execute(_text(
                    "ALTER TABLE processed_files MODIFY COLUMN file_content LONGBLOB"
                ))
                conn.commit()
                print("[Migration] Changed file_content to LONGBLOB")
    except Exception as e:
        print(f"[Migration] file_content column update failed: {e}")

def _ensure_processed_files_unique_constraint():
    """
    Migrate processed_files table:
      1. Drop any old unique key on (user_id, filename) that blocks IIFL from
         uploading the same file for both EQ and FNO.
      2. Add the correct (user_id, filename, file_type) unique key so the same
         filename can be stored once per file_type.
    Safe to run on a fresh DB -- both steps are no-ops if already correct.
    """
    try:
        with engine.connect() as conn:
            # Step 1: scan for any unique index that does NOT include file_type
            rows = conn.execute(_text("""
                SELECT DISTINCT INDEX_NAME
                FROM information_schema.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME   = 'processed_files'
                  AND NON_UNIQUE   = 0
                  AND INDEX_NAME  != 'PRIMARY'
                  AND INDEX_NAME  != 'uq_user_filename_filetype'
            """)).fetchall()

            for row in rows:
                idx_name = row[0]
                cols = conn.execute(_text("""
                    SELECT COLUMN_NAME
                    FROM information_schema.STATISTICS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME   = 'processed_files'
                      AND INDEX_NAME   = :idx
                    ORDER BY SEQ_IN_INDEX
                """), {"idx": idx_name}).fetchall()
                col_names = [c[0] for c in cols]
                if "file_type" not in col_names:
                    try:
                        conn.execute(_text(
                            f"ALTER TABLE processed_files DROP INDEX `{idx_name}`"
                        ))
                        conn.commit()
                        print(f"[Migration] Dropped stale unique index '{idx_name}' "
                              f"(cols: {col_names}) from processed_files")
                    except Exception as drop_err:
                        conn.rollback()
                        print(f"[Migration] Could not drop index '{idx_name}': {drop_err}")

            # Step 2: add correct (user_id, filename, file_type) unique key
            try:
                conn.execute(_text("""
                    ALTER TABLE processed_files
                    ADD UNIQUE KEY `uq_user_filename_filetype` (user_id, filename, file_type)
                """))
                conn.commit()
                print("[Migration] Added uq_user_filename_filetype to processed_files")
            except Exception:
                conn.rollback()   # already exists -- fine

    except Exception as e:
        print(f"[Migration] processed_files constraint migration failed: {e}")

def _ensure_accounts_role_column():
    """
    Add role + master_account_id columns to accounts table if missing.
    Safe on fresh DB (no-op if columns already present).
    Sets the lowest account id as 'master', all others as 'child'.
    """
    try:
        with engine.connect() as conn:
            try:
                conn.execute(_text(
                    "ALTER TABLE accounts ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'child'"
                ))
                conn.commit()
                print("[Migration] Added role column to accounts")
            except Exception:
                conn.rollback()

            try:
                conn.execute(_text(
                    "ALTER TABLE accounts ADD COLUMN master_account_id INT NULL"
                ))
                conn.commit()
                print("[Migration] Added master_account_id column to accounts")
            except Exception:
                conn.rollback()

            # Mark the first-created account as master
            try:
                conn.execute(_text("""
                    UPDATE accounts
                    SET role = 'master'
                    WHERE id = (SELECT min_id FROM (SELECT MIN(id) AS min_id FROM accounts) AS t)
                """))
                conn.commit()
                print("[Migration] Marked lowest account id as master")
            except Exception as e:
                conn.rollback()
                print(f"[Migration] Could not set master role: {e}")
    except Exception as e:
        print(f"[Migration] accounts role column migration failed: {e}")

def _ensure_users_referral_id_column():
    """
    Add referral_id column to users table if missing.
    referral_id points to the master user's ID for child accounts.
    Safe on fresh DB -- no-op if column already present.
    """
    try:
        with engine.connect() as conn:
            try:
                conn.execute(_text(
                    "ALTER TABLE users ADD COLUMN referral_id INT NULL"
                ))
                conn.commit()
                print("[Migration] Added referral_id column to users")
            except Exception:
                conn.rollback()   # already exists -- fine
    except Exception as e:
        print(f"[Migration] referral_id migration failed: {e}")

# ---- New migrations for FNO tables ----

def _ensure_fno_dividend_adjustments_table():
    """
    Safe migration: add fno_dividend_adjustments table and its columns.
    No-op if the table already exists.
    SQLAlchemy's create_all handles the table creation; this helper only
    adds columns that might be missing in an existing table from an older
    migration.
    """
    try:
        with engine.connect() as conn:
            # Add expiry_date column if missing (added after initial schema)
            try:
                conn.execute(_text(
                    "ALTER TABLE fno_dividend_adjustments "
                    "ADD COLUMN expiry_date VARCHAR(10) NULL"
                ))
                conn.commit()
                print("[Migration] Added expiry_date to fno_dividend_adjustments")
            except Exception:
                conn.rollback()  # column already exists -- fine

            # Add scenario column if missing
            try:
                conn.execute(_text(
                    "ALTER TABLE fno_dividend_adjustments "
                    "ADD COLUMN scenario VARCHAR(2) NOT NULL DEFAULT 'A'"
                ))
                conn.commit()
                print("[Migration] Added scenario to fno_dividend_adjustments")
            except Exception:
                conn.rollback()
    except Exception as e:
        print(f"[Migration] fno_dividend_adjustments migration: {e}")

def _ensure_fno_synthetic_transactions_table():
    """
    Safe migration: ensure fno_synthetic_transactions exists.
    SQLAlchemy create_all handles table creation; this is a safety guard
    for production DBs where create_all might not be re-run.
    """
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS fno_synthetic_transactions (
                    id               INT AUTO_INCREMENT PRIMARY KEY,
                    user_id          INT          NOT NULL,
                    adjustment_id    INT          NULL,
                    underlying       VARCHAR(100) NOT NULL,
                    instrument_type  VARCHAR(5)   NOT NULL,
                    expiry_date      VARCHAR(10)  NULL,
                    strike_price     FLOAT        DEFAULT 0.0,
                    trade_type       VARCHAR(5)   NOT NULL,
                    quantity         FLOAT        NOT NULL,
                    price            FLOAT        DEFAULT 0.0,
                    trade_date       VARCHAR(10)  NOT NULL,
                    source           VARCHAR(50)  DEFAULT 'SYNTHETIC_ADJUSTMENT',
                    notes            TEXT         NULL,
                    created_at       DATETIME     DEFAULT NOW(),
                    INDEX idx_fno_syn_user_und    (user_id, underlying),
                    INDEX idx_fno_syn_user_adj    (user_id, adjustment_id),
                    INDEX idx_fno_syn_user_expiry (user_id, expiry_date)
                )
            """))
            conn.commit()
            print("[Migration] fno_synthetic_transactions table ensured")
    except Exception as e:
        print(f"[Migration] fno_synthetic_transactions: {e}")

def _ensure_buyback_override_columns():
    """
    Safe migration: add actual_tendered_qty, actual_tendered_price, target_isin, target_symbol, cost_split_pct to corporate_actions.
    """
    try:
        with engine.connect() as conn:
            for col_sql, col_name in [
                ("ADD COLUMN actual_tendered_qty FLOAT NULL", "actual_tendered_qty"),
                ("ADD COLUMN actual_tendered_price FLOAT NULL", "actual_tendered_price"),
                ("ADD COLUMN target_isin VARCHAR(20) DEFAULT ''", "target_isin"),
                ("ADD COLUMN target_symbol VARCHAR(100) DEFAULT ''", "target_symbol"),
                ("ADD COLUMN cost_split_pct FLOAT DEFAULT 0.0", "cost_split_pct"),
            ]:
                try:
                    conn.execute(_text(f"ALTER TABLE corporate_actions {col_sql}"))
                    conn.commit()
                    print(f"[Migration] Added {col_name} to corporate_actions")
                except Exception:
                    conn.rollback()
    except Exception as e:
        print(f"[Migration] corporate_actions columns migration: {e}")

def _ensure_buyback_price_master_table():
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS buyback_price_master (
                    id               INT AUTO_INCREMENT PRIMARY KEY,
                    symbol           VARCHAR(100) NOT NULL,
                    isin             VARCHAR(20)  NULL,
                    ex_date          VARCHAR(10)  NOT NULL,
                    buyback_price    FLOAT        NOT NULL,
                    source           VARCHAR(50)  DEFAULT 'user_override',
                    created_at       DATETIME     DEFAULT NOW(),
                    updated_at       DATETIME     DEFAULT NOW() ON UPDATE NOW(),
                    UNIQUE KEY uq_bb_sym_date (symbol, ex_date),
                    INDEX idx_bb_sym (symbol),
                    INDEX idx_bb_ex_date (ex_date)
                )
            """))
            conn.commit()

            try:
                conn.execute(_text("""
                    INSERT IGNORE INTO buyback_price_master (symbol, isin, ex_date, buyback_price, source)
                    SELECT symbol, isin, ex_date, actual_tendered_price, 'existing_ca'
                    FROM corporate_actions
                    WHERE action_type = 'BUYBACK' AND actual_tendered_price IS NOT NULL AND actual_tendered_price > 0
                """))
                conn.commit()
            except Exception:
                conn.rollback()

            print("[Migration] buyback_price_master table ensured")
    except Exception as e:
        print(f"[Migration] buyback_price_master table migration: {e}")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def _ensure_users_username_account_constraint():
    try:
        with engine.connect() as conn:
            # Step 1: Drop the global unique constraint on username
            rows = conn.execute(_text("""
                SELECT DISTINCT INDEX_NAME
                FROM information_schema.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME   = 'users'
                  AND NON_UNIQUE   = 0
                  AND INDEX_NAME  != 'PRIMARY'
                  AND INDEX_NAME  != 'uq_account_username'
            """)).fetchall()
            
            for row in rows:
                idx_name = row[0]
                cols = conn.execute(_text("""
                    SELECT COLUMN_NAME
                    FROM information_schema.STATISTICS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME   = 'users'
                      AND INDEX_NAME   = :idx
                    ORDER BY SEQ_IN_INDEX
                """), {"idx": idx_name}).fetchall()
                col_names = [c[0] for c in cols]
                
                if "username" in col_names and "account_id" not in col_names:
                    try:
                        conn.execute(_text(f"ALTER TABLE users DROP INDEX {idx_name}"))
                        conn.commit()
                        print(f"[Migration] Dropped global unique index '{idx_name}' from users")
                    except Exception as drop_err:
                        conn.rollback()
                        print(f"[Migration] Could not drop index '{idx_name}': {drop_err}")

            # Step 2: Add the composite unique constraint
            try:
                conn.execute(_text("""
                    ALTER TABLE users
                    ADD UNIQUE KEY `uq_account_username` (username, account_id)
                """))
                conn.commit()
                print("[Migration] Added uq_account_username to users")
            except Exception:
                conn.rollback() # Already exists, or some error
    except Exception as e:
        print(f"[Migration] username constraint migration failed: {e}")

def _ensure_user_groups_name_account_constraint():
    """Migrate user_groups.name from global unique to (name, account_id) unique."""
    try:
        with engine.connect() as conn:
            rows = conn.execute(_text("""
                SELECT DISTINCT INDEX_NAME
                FROM information_schema.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME   = 'user_groups'
                  AND NON_UNIQUE   = 0
                  AND INDEX_NAME  != 'PRIMARY'
                  AND INDEX_NAME  != 'uq_account_groupname'
            """)).fetchall()

            for row in rows:
                idx_name = row[0]
                cols = conn.execute(_text("""
                    SELECT COLUMN_NAME
                    FROM information_schema.STATISTICS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME   = 'user_groups'
                      AND INDEX_NAME   = :idx
                    ORDER BY SEQ_IN_INDEX
                """), {"idx": idx_name}).fetchall()
                col_names = [c[0] for c in cols]

                if "name" in col_names and "account_id" not in col_names:
                    try:
                        conn.execute(_text(f"ALTER TABLE user_groups DROP INDEX `{idx_name}`"))
                        conn.commit()
                        print(f"[Migration] Dropped global unique index '{idx_name}' from user_groups")
                    except Exception as drop_err:
                        conn.rollback()
                        print(f"[Migration] Could not drop index '{idx_name}' from user_groups: {drop_err}")

            try:
                conn.execute(_text("""
                    ALTER TABLE user_groups
                    ADD UNIQUE KEY `uq_account_groupname` (name, account_id)
                """))
                conn.commit()
                print("[Migration] Added uq_account_groupname to user_groups")
            except Exception:
                conn.rollback()
    except Exception as e:
        print(f"[Migration] user_groups constraint migration failed: {e}")

def _ensure_user_factor_settings_table():
    """
    Ensure the user_factor_settings table exists for storing dashboard preferences.
    Migrate to composite primary key (user_id, engine) if necessary.
    """
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS user_factor_settings (
                    user_id INT,
                    engine VARCHAR(50) DEFAULT 'intraday',
                    weights_json TEXT,
                    lookbacks_json TEXT,
                    updated_at DATETIME DEFAULT NOW() ON UPDATE NOW(),
                    PRIMARY KEY (user_id, engine)
                )
            """))
            conn.commit()
            
            # Check if engine column exists and migrate if it does not
            try:
                conn.execute(_text("ALTER TABLE user_factor_settings ADD COLUMN engine VARCHAR(50) DEFAULT 'intraday'"))
                conn.commit()
                print("[Migration] Added engine column to user_factor_settings")
                
                # Drop old primary key and add new composite key
                conn.execute(_text("ALTER TABLE user_factor_settings DROP PRIMARY KEY, ADD PRIMARY KEY (user_id, engine)"))
                conn.commit()
                print("[Migration] Updated primary key for user_factor_settings to (user_id, engine)")
            except Exception:
                conn.rollback() # column already exists, meaning migration was already run

            print("[Migration] user_factor_settings table ensured")
    except Exception as e:
        print(f"[Migration] user_factor_settings: {e}")

def _ensure_user_tracking_tables_and_columns():
    """
    Ensure user_tracking_settings table exists and RecommendationTracking
    has tracking_mode, entry_time, and exit_reason columns.
    """
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS user_tracking_settings (
                    user_id INT PRIMARY KEY,
                    fno_target_profit FLOAT DEFAULT 10000.0,
                    fno_stop_loss FLOAT DEFAULT -5000.0,
                    equity_target_roi FLOAT DEFAULT 10.0,
                    equity_stop_loss_roi FLOAT DEFAULT -5.0,
                    min_confidence_cutoff FLOAT DEFAULT 50.0,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                )
            """))
            conn.commit()

            # Migrate user_tracking_settings columns if missing
            try:
                conn.execute(_text("ALTER TABLE user_tracking_settings ADD COLUMN min_confidence_cutoff FLOAT DEFAULT 50.0"))
                conn.commit()
            except Exception:
                conn.rollback()

            # Migrate recommendation_tracking columns if missing
            cols = [
                ("tracking_mode", "VARCHAR(10) DEFAULT 'AUTO'"),
                ("entry_time", "VARCHAR(10) NULL"),
                ("exit_reason", "VARCHAR(100) NULL"),
            ]
            for col_name, col_def in cols:
                try:
                    conn.execute(_text(f"ALTER TABLE recommendation_tracking ADD COLUMN {col_name} {col_def}"))
                    conn.commit()
                    print(f"[Migration] Added {col_name} column to recommendation_tracking")
                except Exception:
                    conn.rollback()


            print("[Migration] user_tracking_settings and recommendation_tracking columns ensured")
    except Exception as e:
        print(f"[Migration] user_tracking: {e}")

def _ensure_performance_indexes():
    """
    Ensure performance indexes are created on existing databases.
    These match the new indexes added to models.py for Pnl, Intraday, FnoPnl, LedgerEntry, BrokerHolding.
    """
    indexes = [
        # table_name, index_name, "column1, column2, ..."
        ("pnl", "idx_pnl_user_sym_date", "user_id, symbol, sell_date"),
        ("intraday", "idx_intraday_user_sym_date", "user_id, symbol, trade_date"),
        ("fno_pnl", "idx_fno_pnl_user_sym_date", "user_id, symbol, sell_date"),
        ("ledger_entries", "idx_ledger_user_date", "user_id, date"),
        ("broker_holdings", "idx_bh_user_sym_broker", "user_id, symbol, broker"),
    ]
    try:
        with engine.connect() as conn:
            for table, idx_name, columns in indexes:
                res = conn.execute(_text(f"""
                    SELECT COUNT(1) 
                    FROM information_schema.STATISTICS 
                    WHERE table_schema=DATABASE() 
                      AND table_name='{table}' 
                      AND index_name='{idx_name}'
                """)).scalar()
                
                if not res:
                    try:
                        conn.execute(_text(f"CREATE INDEX `{idx_name}` ON `{table}` ({columns})"))
                        conn.commit()
                        print(f"[Migration] Added index '{idx_name}' to '{table}'")
                    except Exception as e:
                        conn.rollback()
                        print(f"[Migration] Failed to add index '{idx_name}' to '{table}': {e}")
    except Exception as e:
        print(f"[Migration] Performance indexes migration failed: {e}")

def _ensure_fifo_checkpoints_table():
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
            CREATE TABLE IF NOT EXISTS fifo_checkpoints (
                user_id INT PRIMARY KEY,
                last_txn_id INT,
                last_ca_id INT,
                last_trade_date DATE,
                buy_lots_json LONGTEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            )
            """))
            conn.commit()
            print("[Migration] Created fifo_checkpoints table")
    except Exception as e:
        print(f"[Migration] Failed to create fifo_checkpoints: {e}")

def _ensure_extra_indexes():
    indexes = [
        ("wishlists", "idx_wl_user_symbol", "user_id, symbol"),
        ("scrip_master_cache", "idx_scrip_symroot_exch_type", "symbol_root, exch, exch_type"),
        ("scrip_master_cache", "idx_scrip_exch_type_root_code", "exch, exch_type, symbol_root, scrip_code, lot_size"),
        ("scrip_master_cache", "idx_scrip_exch_type_name", "exch, exch_type, name, scrip_code"),
        ("scrip_master_cache", "idx_scrip_code_data", "scrip_code, scrip_data"),
        ("historical_prices", "idx_hist_code_date_desc", "scrip_code, trade_date"),
        ("historical_prices", "idx_hist_code_date_close", "scrip_code, trade_date, close_price"),
        ("recommendation_tracking", "idx_rec_track_user_status", "user_id, status"),
        ("recommendation_tracking", "idx_rec_track_user_sym_status", "user_id, symbol, status"),
        ("stock_master_mapping", "idx_smm_isin_canonical", "isin, canonical_symbol"),
        ("user_stock_symbol_mapping", "idx_usm_symbol_isin", "symbol, isin"),
        ("transactions", "idx_txn_user_date", "user_id, trade_date"),
        ("transactions", "idx_txn_user_seg_sym", "user_id, segment, symbol"),
        ("transactions", "idx_txn_user_seg_isin", "user_id, segment, isin"),
        ("holdings", "idx_holdings_user_seg_qty_inv", "user_id, segment, quantity, total_invested"),
        ("corporate_actions", "idx_ca_user_sym_ex", "user_id, symbol, ex_date"),
        ("fno_open_positions", "idx_fno_open_user_exp_qty", "user_id, expiry_date, open_qty"),
        ("nse_equity_master", "idx_nem_isin_series", "series, isin"),
        ("corporate_actions", "idx_ca_user_symbol", "user_id, symbol"),
        ("corporate_actions", "idx_ca_user_ex_id", "user_id, ex_date, id"),
        ("corporate_actions", "idx_ca_symbol_type_date", "symbol, action_type, ex_date"),
        ("user_stock_symbol_mapping", "idx_usm_user_broker_symbol", "user_id, broker, symbol"),
        ("scrip_master_cache", "idx_scrip_fno_lookup", "exch, exch_type, expiry, symbol_root, lot_size"),
    ]
    try:
        with engine.connect() as conn:
            for table, idx_name, columns in indexes:
                res = conn.execute(_text(f"""
                    SELECT COUNT(1) FROM information_schema.STATISTICS
                    WHERE table_schema=DATABASE() AND table_name='{table}' AND index_name='{idx_name}'
                """)).scalar()
                if not res:
                    try:
                        conn.execute(_text(f"CREATE INDEX `{idx_name}` ON `{table}` ({columns})"))
                        conn.commit()
                        print(f"[Migration] Added index '{idx_name}' to '{table}'")
                    except Exception as e:
                        conn.rollback()
                        print(f"[Migration] Failed '{idx_name}': {e}")
    except Exception as e:
        print(f"[Migration] extra indexes failed: {e}")

def _ensure_ledger_double_precision():
    """Ensure monetary columns in ledger tables use DOUBLE to prevent float precision loss."""
    ddls = [
        "ALTER TABLE ledger_entries MODIFY COLUMN debit DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_entries MODIFY COLUMN credit DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_entries MODIFY COLUMN balance DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN opening_balance DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN closing_balance DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN funds_added DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN funds_withdrawn DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN total_charges DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN eq_net DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN fno_net DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN margin_blocked DOUBLE DEFAULT 0",
        "ALTER TABLE ledger_period_summaries MODIFY COLUMN margin_released DOUBLE DEFAULT 0",
    ]
    try:
        with engine.connect() as conn:
            for ddl in ddls:
                try:
                    conn.execute(_text(ddl))
                    conn.commit()
                except Exception:
                    conn.rollback()
            print("[Migration] Ledger DOUBLE precision columns ensured")
    except Exception as e:
        print(f"[Migration] Ledger double precision migration: {e}")

def _ensure_recommendation_tracking_table():
    """
    Safe migration: create recommendation_tracking table.
    Stores every recommendation the user wants to track, whether it came
    from the system (Covered Call / New PE / Loss Recovery / 5%) or was
    added manually.  No-op if the table already exists.
    """
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS recommendation_tracking (
                    id                      INT AUTO_INCREMENT PRIMARY KEY,
                    user_id                 INT NOT NULL,

                    source_strategy         VARCHAR(50)  NOT NULL DEFAULT 'manual',
                    recommendation_snapshot JSON         NULL,

                    symbol                  VARCHAR(100) NOT NULL,
                    instrument_type         VARCHAR(5)   NOT NULL DEFAULT 'EQ',
                    trade_type              VARCHAR(5)   NOT NULL DEFAULT 'BUY',
                    strike_price            FLOAT        DEFAULT 0,
                    expiry_date             VARCHAR(10)  NULL,

                    entry_date              VARCHAR(10)  NOT NULL,
                    entry_price             FLOAT        NOT NULL DEFAULT 0,
                    quantity                FLOAT        NOT NULL DEFAULT 0,
                    lot_size                INT          DEFAULT 0,

                    status                  VARCHAR(20)  NOT NULL DEFAULT 'OPEN',
                    close_date              VARCHAR(10)  NULL,
                    close_price             FLOAT        NULL,
                    realized_pnl            FLOAT        NULL,
                    strategy_correct        TINYINT(1)   NULL,

                    notes                   TEXT         NULL,
                    created_at              DATETIME     DEFAULT NOW(),
                    updated_at              DATETIME     DEFAULT NOW() ON UPDATE NOW(),

                    INDEX idx_rt_user_status  (user_id, status),
                    INDEX idx_rt_user_symbol  (user_id, symbol),
                    INDEX idx_rt_user_expiry  (user_id, expiry_date),
                    INDEX idx_rt_user_date    (user_id, entry_date)
                )
            """))
            conn.commit()
            print("[Migration] recommendation_tracking table ensured")
    except Exception as e:
        print(f"[Migration] recommendation_tracking: {e}")


def _ensure_ipo_master_table():
    """Ensure the ipo_master table exists for automatic IPO allotment detection."""
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS ipo_master (
                    id           INT AUTO_INCREMENT PRIMARY KEY,
                    symbol       VARCHAR(50)  NOT NULL UNIQUE,
                    company_name VARCHAR(200) NOT NULL,
                    isin         VARCHAR(20)  NULL,
                    series       VARCHAR(10)  NOT NULL DEFAULT 'EQ',
                    listing_date VARCHAR(10)  NOT NULL,
                    issue_price  FLOAT        NOT NULL DEFAULT 0.0,
                    issue_type   VARCHAR(20)  NOT NULL DEFAULT 'IPO',
                    lot_size     INT          NOT NULL DEFAULT 1,
                    created_at   DATETIME     DEFAULT CURRENT_TIMESTAMP,
                    updated_at   DATETIME     DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                    INDEX idx_ipo_symbol (symbol),
                    INDEX idx_ipo_isin   (isin),
                    INDEX idx_ipo_date   (listing_date)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """))
            conn.commit()
            print("[Migration] ipo_master table ensured")
    except Exception as e:
        print(f"[Migration] ipo_master: {e}")


def _ensure_data_source_sync_status_table():
    """Ensure data_source_sync_status exists to track daily sync of background sources."""
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS data_source_sync_status (
                    source_key      VARCHAR(50)  PRIMARY KEY,
                    source_name     VARCHAR(100) NOT NULL,
                    status          VARCHAR(20)  NOT NULL DEFAULT 'PENDING',
                    last_attempt_at DATETIME     NULL,
                    last_success_at DATETIME     NULL,
                    records_count   INT          DEFAULT 0,
                    error_message   TEXT         NULL,
                    created_at      DATETIME     DEFAULT CURRENT_TIMESTAMP,
                    updated_at      DATETIME     DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """))
            conn.commit()
            print("[Migration] data_source_sync_status table ensured")
    except Exception as e:
        print(f"[Migration] data_source_sync_status: {e}")

def _ensure_transactions_trade_id_default():
    """Ensure trade_id in transactions and fno_transactions has DEFAULT '' so raw inserts don't fail."""
    try:
        with engine.connect() as conn:
            try:
                conn.execute(_text("ALTER TABLE transactions MODIFY COLUMN trade_id VARCHAR(50) NOT NULL DEFAULT ''"))
                conn.commit()
                print("[Migration] Added DEFAULT '' to transactions.trade_id")
            except Exception as e:
                conn.rollback()
                print(f"[Migration] transactions trade_id default: {e}")
            try:
                conn.execute(_text("ALTER TABLE fno_transactions MODIFY COLUMN trade_id VARCHAR(50) NOT NULL DEFAULT ''"))
                conn.commit()
                print("[Migration] Added DEFAULT '' to fno_transactions.trade_id")
            except Exception as e:
                conn.rollback()
                print(f"[Migration] fno_transactions trade_id default: {e}")
    except Exception as e:
        print(f"[Migration] trade_id default migration failed: {e}")


def _ensure_upcoming_corporate_events_table():
    """Ensure upcoming_corporate_events table exists to store calendar events, results, board meetings and corp actions."""
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS upcoming_corporate_events (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    symbol VARCHAR(100) NOT NULL,
                    company_name VARCHAR(200) NULL,
                    event_type VARCHAR(50) NOT NULL,
                    purpose VARCHAR(500) NOT NULL,
                    description TEXT NULL,
                    event_date DATE NOT NULL,
                    source VARCHAR(50) DEFAULT 'nse_api',
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                    UNIQUE KEY uq_upcoming_event (symbol, event_type, event_date, purpose(190)),
                    KEY idx_upcoming_sym_date (symbol, event_date),
                    KEY idx_upcoming_date (event_date),
                    KEY idx_upcoming_type_date (event_type, event_date)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """))
            conn.commit()
            print("[Migration] upcoming_corporate_events table ensured")
    except Exception as e:
        print(f"[Migration] upcoming_corporate_events: {e}")


def _ensure_broker_pnl_lots_table():
    """Broker P&L evidence: lot rows, opening lots and scrip/contract totals exactly as printed by the broker."""
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS broker_pnl_lots (
                    id              INT AUTO_INCREMENT PRIMARY KEY,
                    user_id         INT NOT NULL,
                    broker          VARCHAR(30) NOT NULL,
                    segment         VARCHAR(5) NOT NULL,
                    record_type     VARCHAR(10) NOT NULL,
                    statement_from  DATE NULL,
                    statement_to    DATE NULL,
                    source_file     VARCHAR(255) NULL,
                    file_hash       CHAR(32) NOT NULL,
                    scrip           VARCHAR(150) NOT NULL,
                    isin            VARCHAR(20) DEFAULT '',
                    underlying      VARCHAR(60) DEFAULT '',
                    instrument_type VARCHAR(10) DEFAULT '',
                    expiry_date     DATE NULL,
                    strike_price    DOUBLE DEFAULT 0,
                    quantity        DOUBLE NOT NULL DEFAULT 0,
                    buy_date        DATE NULL,
                    buy_rate        DOUBLE NULL,
                    buy_charges     DOUBLE DEFAULT 0,
                    buy_value       DOUBLE NULL,
                    sell_date       DATE NULL,
                    sell_rate       DOUBLE NULL,
                    sell_charges    DOUBLE DEFAULT 0,
                    sell_value      DOUBLE NULL,
                    st_pnl          DOUBLE DEFAULT 0,
                    lt_pnl          DOUBLE DEFAULT 0,
                    intraday_pnl    DOUBLE DEFAULT 0,
                    total_pnl       DOUBLE DEFAULT 0,
                    buy_flag        VARCHAR(5) DEFAULT '',
                    sell_flag       VARCHAR(5) DEFAULT '',
                    row_no          INT NOT NULL,
                    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE KEY uq_bpl_file_row (user_id, file_hash, row_no),
                    KEY idx_bpl_user_scrip (user_id, broker, segment, scrip),
                    KEY idx_bpl_user_isin (user_id, isin),
                    KEY idx_bpl_user_dates (user_id, sell_date, buy_date)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            conn.commit()
            print("[Migration] broker_pnl_lots table ensured")
    except Exception as e:
        print(f"[Migration] broker_pnl_lots: {e}")


def _ensure_position_events_table():
    """Typed, dated reconciliation events with batch_id for 1-click resolve and atomic undo."""
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS position_events (
                    id               INT AUTO_INCREMENT PRIMARY KEY,
                    user_id          INT NOT NULL,
                    batch_id         VARCHAR(40) NOT NULL,
                    broker           VARCHAR(30) NOT NULL,
                    segment          VARCHAR(5) NOT NULL,
                    event_type       VARCHAR(30) NOT NULL,
                    symbol           VARCHAR(150) NOT NULL,
                    isin             VARCHAR(20) DEFAULT '',
                    event_date       DATE NULL,
                    quantity         DOUBLE DEFAULT 0,
                    price            DOUBLE DEFAULT 0,
                    evidence_summary VARCHAR(500) DEFAULT '',
                    status           VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
                    created_at       DATETIME DEFAULT CURRENT_TIMESTAMP,
                    KEY idx_pe_user_batch (user_id, batch_id),
                    KEY idx_pe_user_status (user_id, status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            conn.commit()
            print("[Migration] position_events table ensured")
    except Exception as e:
        print(f"[Migration] position_events: {e}")


def _ensure_recon_acceptances_table():
    """Reconciliation rows the user accepted as explained. No trade data is changed."""
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS recon_acceptances (
                    id                  INT AUTO_INCREMENT PRIMARY KEY,
                    user_id             INT NOT NULL,
                    broker              VARCHAR(30) NOT NULL,
                    segment             VARCHAR(5) NOT NULL,
                    period_from         DATE NOT NULL,
                    period_to           DATE NOT NULL,
                    row_key             VARCHAR(150) NOT NULL,
                    accepted_difference DOUBLE NOT NULL,
                    reason_code         VARCHAR(40) NOT NULL,
                    note                VARCHAR(500) DEFAULT '',
                    status              VARCHAR(10) NOT NULL DEFAULT 'ACTIVE',
                    created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE KEY uq_ra (user_id, broker, segment, period_from, period_to, row_key),
                    KEY idx_ra_user (user_id, status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            conn.commit()
            print("[Migration] recon_acceptances table ensured")
    except Exception as e:
        print(f"[Migration] recon_acceptances: {e}")


def _ensure_broker_holding_snapshots_table():
    """Every uploaded broker holdings statement, kept as dated evidence for provisional lots."""
    try:
        with engine.connect() as conn:
            conn.execute(_text("""
                CREATE TABLE IF NOT EXISTS broker_holding_snapshots (
                    id           INT AUTO_INCREMENT PRIMARY KEY,
                    user_id      INT NOT NULL,
                    broker       VARCHAR(30) NOT NULL,
                    as_of_date   DATE NOT NULL,
                    source_file  VARCHAR(255) NULL,
                    file_hash    CHAR(32) NOT NULL,
                    row_no       INT NOT NULL,
                    symbol       VARCHAR(150) NOT NULL,
                    isin         VARCHAR(20) DEFAULT '',
                    quantity     DOUBLE NOT NULL,
                    qty_long_term DOUBLE NULL,
                    avg_cost     DOUBLE NULL,
                    market_price DOUBLE NULL,
                    created_at   DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE KEY uq_bhs (user_id, file_hash, row_no),
                    KEY idx_bhs_user_date (user_id, broker, as_of_date)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            conn.commit()
            print("[Migration] broker_holding_snapshots table ensured")
    except Exception as e:
        print(f"[Migration] broker_holding_snapshots: {e}")

_MIGRATIONS_RUN = False

def run_all_migrations():
    """Run all schema migrations once at application startup."""
    global _MIGRATIONS_RUN
    if _MIGRATIONS_RUN:
        return
    _MIGRATIONS_RUN = True
    print("[Migration] Running startup database migrations...")
    _ensure_file_content_is_longblob()
    _ensure_processed_files_unique_constraint()
    _ensure_accounts_role_column()
    _ensure_users_referral_id_column()
    _ensure_fno_dividend_adjustments_table()
    _ensure_fno_synthetic_transactions_table()
    _ensure_buyback_override_columns()
    _ensure_buyback_price_master_table()
    _ensure_users_username_account_constraint()
    _ensure_user_groups_name_account_constraint()
    _ensure_user_factor_settings_table()
    _ensure_user_tracking_tables_and_columns()
    _ensure_performance_indexes()
    _ensure_fifo_checkpoints_table()
    _ensure_extra_indexes()
    _ensure_ledger_double_precision()
    _ensure_recommendation_tracking_table()
    _ensure_ipo_master_table()
    _ensure_data_source_sync_status_table()
    _ensure_transactions_trade_id_default()
    _ensure_upcoming_corporate_events_table()
    _ensure_broker_pnl_lots_table()
    _ensure_position_events_table()
    _ensure_recon_acceptances_table()
    _ensure_broker_holding_snapshots_table()
    print("[Migration] All startup database migrations completed.")
