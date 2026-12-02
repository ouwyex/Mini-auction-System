"""Small SQLite helpers used by the Flask application."""
import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "auction.db"

# Columns added after the first version; ensure_schema adds them to older databases.
LATER_USER_COLUMNS = {
    "first_name": "TEXT",
    "last_name": "TEXT",
    "balance": "REAL NOT NULL DEFAULT 0 CHECK (balance >= 0)",
    # Two-factor authentication.
    "totp_secret": "TEXT",
    "totp_enabled": "INTEGER NOT NULL DEFAULT 0 CHECK (totp_enabled IN (0, 1))",
    "totp_last_step": "INTEGER",
    "security_epoch": "INTEGER NOT NULL DEFAULT 0",
}
# Same idea for login_failures (known-device flag added after the table was first created).
LATER_LOGIN_FAILURE_COLUMNS = {
    "known_device": "INTEGER NOT NULL DEFAULT 0 CHECK (known_device IN (0, 1))",
    "kind": "TEXT NOT NULL DEFAULT 'password' CHECK (kind IN ('password', 'second_factor'))",
}
# Same idea for the lots table (item swaps).
LATER_LOT_COLUMNS = {
    "accepts_swaps": "INTEGER NOT NULL DEFAULT 0 CHECK (accepts_swaps IN (0, 1))",
    "category": "TEXT NOT NULL DEFAULT 'other'",
    "photo": "TEXT",
    "item_condition": "TEXT NOT NULL DEFAULT 'used' CHECK (item_condition IN "
                      "('new', 'like_new', 'good', 'used', 'for_parts'))",
    "reserve_price": "REAL CHECK (reserve_price IS NULL OR reserve_price > 0)",
    "buy_now_price": "REAL CHECK (buy_now_price IS NULL OR buy_now_price > 0)",
    "deal_status": "TEXT CHECK (deal_status IS NULL OR deal_status IN ('pending', 'sent', 'received'))",
    "views": "INTEGER NOT NULL DEFAULT 0",
}


def get_db():
    """Open a connection for the current request and enforce foreign keys."""
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init_db():
    """Create tables from schema.sql if they do not already exist."""
    with get_db() as connection:
        schema = (BASE_DIR / "schema.sql").read_text(encoding="utf-8-sig")
        connection.executescript(schema)


def ensure_schema(connection):
    """Bring an older database up to date without touching its data.

    Creates missing tables and indexes (deposits, wallet_transactions, swap_offers, filter index),
    adds the profile, balance and 2FA columns to an existing users table, and adds lots.accepts_swaps.
    """
    # An interim version stored bid holds in wallet_transactions with different types.
    # Keep that table as a backup instead of deleting it, then create the current one.
    old = connection.execute("SELECT sql FROM sqlite_master WHERE name = 'wallet_transactions'").fetchone()
    if old and "bid_hold" in old[0]:
        connection.execute("DROP INDEX IF EXISTS idx_wallet_user")
        connection.execute("DROP INDEX IF EXISTS idx_wallet_bid")
        connection.execute("ALTER TABLE wallet_transactions RENAME TO wallet_transactions_old_backup")
    # SQLite cannot change a CHECK constraint in place. A wallet table from before seller payouts
    # is renamed, recreated from schema.sql below, and its rows are copied back unchanged.
    rebuild_wallet = bool(old and "bid_hold" not in old[0] and "sale_payout" not in old[0])
    if rebuild_wallet:
        connection.execute("DROP INDEX IF EXISTS idx_wallet_user")
        connection.execute("ALTER TABLE wallet_transactions RENAME TO wallet_transactions_before_payouts")
    connection.executescript((BASE_DIR / "schema.sql").read_text(encoding="utf-8-sig"))
    if rebuild_wallet:
        connection.execute(
            "INSERT INTO wallet_transactions (id, user_id, kind, amount, balance_after, lot_id, description, created_at) "
            "SELECT id, user_id, kind, amount, balance_after, lot_id, description, created_at "
            "FROM wallet_transactions_before_payouts")
        connection.execute("DROP TABLE wallet_transactions_before_payouts")
    existing = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
    for column, definition in LATER_USER_COLUMNS.items():
        if column not in existing:
            connection.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
    existing_failure_columns = {row[1] for row in connection.execute("PRAGMA table_info(login_failures)")}
    for column, definition in LATER_LOGIN_FAILURE_COLUMNS.items():
        if column not in existing_failure_columns:
            connection.execute(f"ALTER TABLE login_failures ADD COLUMN {column} {definition}")
    existing_lot_columns = {row[1] for row in connection.execute("PRAGMA table_info(lots)")}
    for column, definition in LATER_LOT_COLUMNS.items():
        if column not in existing_lot_columns:
            connection.execute(f"ALTER TABLE lots ADD COLUMN {column} {definition}")
    # Created here, not in schema.sql, because older lots tables only get the column just above.
    connection.execute("CREATE INDEX IF NOT EXISTS idx_lots_category ON lots (category, status)")
    # Older lots kept a single photo in lots.photo; list it in lot_photos as the cover.
    connection.execute("INSERT OR IGNORE INTO lot_photos (lot_id, name, position) "
                       "SELECT id, photo, 0 FROM lots WHERE photo IS NOT NULL")
    connection.commit()


if __name__ == "__main__":
    init_db()
    print(f"Database ready: {DATABASE}")
