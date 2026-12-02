-- The auction database: users, lots and bids, money (deposits, wallet history), swaps, social and safety tables.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    first_name TEXT,
    last_name TEXT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'admin')),
    is_blocked INTEGER NOT NULL DEFAULT 0 CHECK (is_blocked IN (0, 1)),
    balance REAL NOT NULL DEFAULT 0 CHECK (balance >= 0),
    -- Two-factor authentication (TOTP). The secret (encrypted with TOTP_ENCRYPTION_KEY) exists while
    -- 2FA is being set up or is on; totp_last_step is the last accepted 30-second step, so a code
    -- cannot be used twice.
    totp_secret TEXT,
    totp_enabled INTEGER NOT NULL DEFAULT 0 CHECK (totp_enabled IN (0, 1)),
    totp_last_step INTEGER,
    -- Raised whenever the account's protection changes (2FA on/off/reset, "log out other sessions",
    -- blocking). Known-device cookies carry it, so raising it cancels every one of them.
    security_epoch INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seller_id INTEGER NOT NULL REFERENCES users(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    start_price REAL NOT NULL CHECK (start_price > 0),
    bid_step REAL NOT NULL CHECK (bid_step > 0),
    current_price REAL NOT NULL,
    closes_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'closed', 'unsold')),
    -- 1 when the seller also accepts offers of another item instead of money.
    accepts_swaps INTEGER NOT NULL DEFAULT 0 CHECK (accepts_swaps IN (0, 1)),
    -- One of the fixed categories in media.py, and an optional photo file name inside uploads/.
    category TEXT NOT NULL DEFAULT 'other',
    photo TEXT,
    -- Item condition, an optional hidden reserve price and an optional "Buy now" price.
    item_condition TEXT NOT NULL DEFAULT 'used'
        CHECK (item_condition IN ('new', 'like_new', 'good', 'used', 'for_parts')),
    reserve_price REAL CHECK (reserve_price IS NULL OR reserve_price > 0),
    buy_now_price REAL CHECK (buy_now_price IS NULL OR buy_now_price > 0),
    -- After a money sale: pending (waiting for hand-over) -> sent (seller) -> received (buyer).
    deal_status TEXT CHECK (deal_status IS NULL OR deal_status IN ('pending', 'sent', 'received')),
    views INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bids (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL REFERENCES lots(id),
    bidder_id INTEGER NOT NULL REFERENCES users(id),
    amount REAL NOT NULL CHECK (amount > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- One deposit (10% of the start price) per user per lot, paid before bidding.
-- status: held while the lot is active; returned (refunded) or applied (kept by the
-- winner as part of the purchase) once it is settled. UNIQUE stops a second deposit
-- for the same user and lot.
CREATE TABLE IF NOT EXISTS deposits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL REFERENCES lots(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    amount REAL NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL DEFAULT 'held' CHECK (status IN ('held', 'returned', 'applied')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (lot_id, user_id)
);

-- Wallet history: one row for every money movement. Positive amounts add to the
-- balance, negative amounts take from it, and balance_after is the running balance.
-- lot_id is a plain reference (no foreign key) so history survives when a lot is deleted.
CREATE TABLE IF NOT EXISTS wallet_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('top_up', 'deposit_paid', 'deposit_returned', 'sale_payout')),
    amount REAL NOT NULL CHECK (amount <> 0),
    balance_after REAL NOT NULL CHECK (balance_after >= 0),
    lot_id INTEGER,
    description TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Speeds up the home page filter (status + price range), deposit lookups and the Wallet page.
CREATE INDEX IF NOT EXISTS idx_lots_status_price ON lots (status, current_price);
CREATE INDEX IF NOT EXISTS idx_deposits_user ON deposits (user_id);
CREATE INDEX IF NOT EXISTS idx_wallet_user ON wallet_transactions (user_id, id);

-- In-app notifications (for example: you have been outbid).
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    lot_id INTEGER REFERENCES lots(id) ON DELETE SET NULL,
    message TEXT NOT NULL,
    notification_type TEXT NOT NULL DEFAULT 'info'
        CHECK (notification_type IN ('info', 'outbid', 'auction_won', 'auction_closed')),
    is_read INTEGER NOT NULL DEFAULT 0 CHECK (is_read IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_notifications_user_unread
    ON notifications(user_id, is_read, created_at DESC);

-- Item swap offers: instead of bidding money, a user offers one of their own items for a
-- lot that has accepts_swaps = 1. The seller accepts or rejects each offer. Accepting one
-- closes the lot as swapped (the lot keeps status 'closed'; the accepted offer marks the swap).
CREATE TABLE IF NOT EXISTS swap_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL REFERENCES lots(id),
    offerer_id INTEGER NOT NULL REFERENCES users(id),
    item_title TEXT NOT NULL,
    item_description TEXT NOT NULL,
    estimated_value REAL CHECK (estimated_value IS NULL OR estimated_value > 0),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'accepted', 'rejected', 'withdrawn', 'expired')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at TEXT
);

-- A user can have only one open offer per lot, but may offer again after a rejection or a
-- withdrawal; a lot can end with at most one accepted offer. Both rules are partial unique indexes.
CREATE UNIQUE INDEX IF NOT EXISTS uq_swap_one_pending ON swap_offers (lot_id, offerer_id) WHERE status = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS uq_swap_one_accepted ON swap_offers (lot_id) WHERE status = 'accepted';
CREATE INDEX IF NOT EXISTS idx_swap_lot_status ON swap_offers (lot_id, status);
CREATE INDEX IF NOT EXISTS idx_swap_offerer ON swap_offers (offerer_id, id);

-- Single-use 2FA recovery codes. Only a SHA-256 hash is stored; used_at is set when a code is spent.
CREATE TABLE IF NOT EXISTS recovery_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    used_at TEXT,
    UNIQUE (user_id, code_hash)
);

-- Login and 2FA attempts, counted per IP and per email (see auth.py). A row is written before the
-- password or code is checked and removed when it was right, so only failures stay. Times are ISO UTC.
CREATE TABLE IF NOT EXISTS login_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    ip TEXT NOT NULL,
    -- 1 when the attempt came from a browser with a valid known-device cookie for this email.
    known_device INTEGER NOT NULL DEFAULT 0 CHECK (known_device IN (0, 1)),
    -- 'password' or 'second_factor' (2FA code, or confirming a change on the Security page).
    kind TEXT NOT NULL DEFAULT 'password' CHECK (kind IN ('password', 'second_factor')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_failures_email ON login_failures (email, ip, created_at);
CREATE INDEX IF NOT EXISTS idx_login_failures_ip ON login_failures (ip, created_at);

-- Server-side sessions: the cookie holds a random token, only its SHA-256 hash is stored here.
-- revoked_at is set on logout, timeout, "log out other devices", blocking and 2FA changes.
CREATE TABLE IF NOT EXISTS user_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ip TEXT,
    user_agent TEXT,
    created_at TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions (user_id, revoked_at);

-- Security log: logins, failures, 2FA changes, session revocations and admin actions.
CREATE TABLE IF NOT EXISTS security_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    email TEXT,
    event TEXT NOT NULL,
    ip TEXT,
    details TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_security_events_user ON security_events (user_id, id);

-- Favorites: lots a user saved to come back to. One row per user and lot.
CREATE TABLE IF NOT EXISTS favorites (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, lot_id)
);

-- Seller ratings: the winner of a lot sold for money may rate its seller once (UNIQUE lot_id).
CREATE TABLE IF NOT EXISTS seller_ratings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL UNIQUE REFERENCES lots(id) ON DELETE CASCADE,
    rater_id INTEGER NOT NULL REFERENCES users(id),
    seller_id INTEGER NOT NULL REFERENCES users(id),
    stars INTEGER NOT NULL CHECK (stars BETWEEN 1 AND 5),
    comment TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_ratings_seller ON seller_ratings (seller_id);

-- Automatic bidding: the most a user is willing to pay. The site bids for them one step at a time.
CREATE TABLE IF NOT EXISTS auto_bids (
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id),
    max_amount REAL NOT NULL CHECK (max_amount > 0),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (lot_id, user_id)
);

-- Up to five photos per lot; position 0 is the cover (also copied to lots.photo).
CREATE TABLE IF NOT EXISTS lot_photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    name TEXT NOT NULL UNIQUE,
    position INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_lot_photos_lot ON lot_photos (lot_id, position);

-- Public questions to the seller and the seller's answers.
CREATE TABLE IF NOT EXISTS lot_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    asker_id INTEGER NOT NULL REFERENCES users(id),
    question TEXT NOT NULL,
    answer TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    answered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_questions_lot ON lot_questions (lot_id, id);

-- Reports about lots for the administrator; one report per user and lot.
CREATE TABLE IF NOT EXISTS lot_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    reporter_id INTEGER NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL CHECK (reason IN ('prohibited', 'fake', 'wrong_category', 'offensive', 'other')),
    details TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'dismissed')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (lot_id, reporter_id)
);

-- "Ending soon" reminders already sent, so each user gets at most one per lot.
CREATE TABLE IF NOT EXISTS lot_reminders (
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (lot_id, user_id)
);

-- Failed log-ins, used to pause log-in after too many wrong passwords.
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_attempts ON login_attempts (email, created_at);

-- Password reset links. Only a hash of the token is stored; a link works once and for 30 minutes.
CREATE TABLE IF NOT EXISTS password_resets (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0 CHECK (used IN (0, 1))
);
