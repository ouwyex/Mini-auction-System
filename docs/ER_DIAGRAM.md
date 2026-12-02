# Database (ER diagram)

SQLite, created from `schema.sql`; older databases are upgraded by `db.ensure_schema` without losing data.
GitHub renders the Mermaid diagram below.

```mermaid
erDiagram
    users ||--o{ lots : sells
    users ||--o{ bids : places
    lots  ||--o{ bids : receives
    users ||--o{ deposits : pays
    lots  ||--o{ deposits : "is guaranteed by"
    users ||--o{ wallet_transactions : "has history"
    users ||--o{ notifications : receives
    lots  ||--o{ swap_offers : "gets offers"
    users ||--o{ swap_offers : offers
    users ||--o{ favorites : saves
    lots  ||--o{ favorites : "is saved in"
    lots  ||--o| seller_ratings : "is rated once"
    users ||--o{ seller_ratings : "writes / receives"
    lots  ||--o{ auto_bids : "has maximums"
    users ||--o{ auto_bids : sets
    lots  ||--o{ lot_photos : shows
    lots  ||--o{ lot_questions : "is asked about"
    users ||--o{ lot_questions : asks
    lots  ||--o{ lot_reports : "is reported"
    users ||--o{ lot_reports : reports
    lots  ||--o{ lot_reminders : reminds
    users ||--o{ password_resets : requests
    users ||--o{ recovery_codes : "keeps (2FA)"
    users ||--o{ user_sessions : "is logged in by"
    users ||--o{ security_events : "is logged in"

    users {
        int id PK
        text email UK
        text password_hash
        text role "user | admin"
        int is_blocked
        real balance "CHECK >= 0"
        text first_name
        text last_name
    }
    lots {
        int id PK
        int seller_id FK
        text title
        real start_price
        real bid_step
        real current_price
        text closes_at
        text status "active | closed | unsold"
        int accepts_swaps
        text category
        text photo "cover"
        text item_condition
        real reserve_price "hidden, optional"
        real buy_now_price "optional"
        text deal_status "pending | sent | received"
        int views
    }
    bids {
        int id PK
        int lot_id FK
        int bidder_id FK
        real amount
    }
    deposits {
        int id PK
        int lot_id FK
        int user_id FK
        real amount "held funds"
        text status "held | returned | applied"
    }
    wallet_transactions {
        int id PK
        int user_id FK
        text kind "top_up | deposit_paid | deposit_returned | sale_payout"
        real amount
        real balance_after
        int lot_id
    }
    auto_bids {
        int lot_id PK
        int user_id PK
        real max_amount
        int active
    }
    swap_offers {
        int id PK
        int lot_id FK
        int offerer_id FK
        text item_title
        text status "pending | accepted | rejected | withdrawn | expired"
    }
    seller_ratings {
        int id PK
        int lot_id UK
        int rater_id FK
        int seller_id FK
        int stars "1-5"
    }
```

Tables not drawn with all columns: `notifications`, `favorites (user_id, lot_id)`, `lot_photos`,
`lot_questions`, `lot_reports (UNIQUE lot_id, reporter_id)`, `lot_reminders`, `login_attempts`,
`password_resets (token_hash, user_id, expires_at, used)`.

### Security tables (two-factor authentication and log-in protection)

- `users` also has `totp_secret` (the 2FA secret, encrypted with `TOTP_ENCRYPTION_KEY`), `totp_enabled`,
  `totp_last_step` (last accepted 30-second step, so a code cannot be used twice) and `security_epoch`
  (raised on every security change; it cancels "known device" cookies).
- `recovery_codes (user_id, code_hash, used_at)`: ten single-use 2FA recovery codes per user; only SHA-256
  hashes are stored, `UNIQUE (user_id, code_hash)`.
- `login_failures (email, ip, known_device, kind, created_at)`: log-in and 2FA attempts used for the limits
  in `auth.py` (per IP, per email and IP, per email; `kind` is `password` or `second_factor`). It replaces
  `login_attempts`, which the application no longer uses.
- `user_sessions (token_hash UNIQUE, user_id, ip, user_agent, created_at, last_seen, revoked_at)`: server-side
  sessions; the cookie holds a random token and only its hash is stored, so logging out really ends a session.
- `security_events (user_id, email, event, ip, details, created_at)`: the security log (log-ins, failures,
  2FA changes, password changes, admin actions).

## Rules the database enforces

- `UNIQUE (lot_id, user_id)` on `deposits`: one deposit per user and lot.
- `CHECK (balance >= 0)` on `users`: a wallet can never go negative, even if application code had a bug.
- `UNIQUE lot_id` on `seller_ratings`: a lot is rated at most once.
- Partial unique indexes on `swap_offers`: one pending offer per user and lot, at most one accepted offer per lot.
- Every balance change writes one `wallet_transactions` row, so `balance = SUM(amount)`; the admin page checks this.
- `UNIQUE token_hash` on `user_sessions` and `UNIQUE (user_id, code_hash)` on `recovery_codes`; `CHECK` constraints keep
  `totp_enabled`, `login_failures.known_device` and `login_failures.kind` to their allowed values.
- `ON DELETE CASCADE` removes a user's recovery codes and sessions with the user; `security_events` keeps the row
  (`ON DELETE SET NULL`), so the log survives.
