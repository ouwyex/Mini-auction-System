"""Wallet and deposit helpers.

Rules:
- Before bidding on a lot, a user pays a deposit of 10% of its start price from
  their wallet balance. A user can pay only one deposit per lot (UNIQUE in the database).
- When the lot closes, the winner's held funds (which cover the full winning bid) are applied to
  the purchase and paid to the seller as a sale payout; every other deposit is returned.
- A balance can never go below zero (checked here and by a CHECK constraint).
- Every change to users.balance writes exactly one wallet_transactions row, so a
  balance always equals the sum of that user's history amounts.

All helpers work inside the caller's transaction and never commit.
"""

from currency import money

TOP_UP = "top_up"
DEPOSIT_PAID = "deposit_paid"
DEPOSIT_RETURNED = "deposit_returned"
SALE_PAYOUT = "sale_payout"

LABELS = {
    TOP_UP: "Top-up",
    DEPOSIT_PAID: "Deposit paid",
    DEPOSIT_RETURNED: "Deposit returned",
    SALE_PAYOUT: "Sale payout",
}
CREDIT_KINDS = {TOP_UP, DEPOSIT_RETURNED, SALE_PAYOUT}
MAX_TOP_UP = 1_000_000.00
DEPOSIT_RATE = 0.10


class InsufficientFunds(ValueError):
    """Raised when a debit would take a balance below zero."""


def get_balance(database, user_id):
    row = database.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
    return row["balance"] if row else 0.0


def record(database, user_id, kind, amount, description, lot_id=None):
    """Apply one money movement and write its history row. Returns the new balance."""
    if kind not in LABELS:
        raise ValueError("Unknown wallet transaction type.")
    amount = round(float(amount), 2)
    if amount == 0 or (amount > 0) != (kind in CREDIT_KINDS):
        raise ValueError("Wallet amount has the wrong sign for this transaction type.")
    current = get_balance(database, user_id)
    new_balance = round(current + amount, 2)
    if new_balance < 0:
        raise InsufficientFunds(
            f"Not enough balance: this bid needs {money(abs(amount))} more available funds but you have {money(current)}. "
            "The bid was not placed. Top up your wallet first."
        )
    database.execute("UPDATE users SET balance = ? WHERE id = ?", (new_balance, user_id))
    database.execute(
        "INSERT INTO wallet_transactions (user_id, kind, amount, balance_after, lot_id, description) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, kind, amount, new_balance, lot_id, description),
    )
    return new_balance


def top_up(database, user_id, amount):
    """Add demo money to a wallet (there is no real payment provider)."""
    return record(database, user_id, TOP_UP, amount, "Wallet top-up")


def deposit_amount(start_price):
    """10% of the start price, in whole cents and never below 0.01."""
    return max(0.01, round(start_price * DEPOSIT_RATE, 2))


def pay_deposit(database, user_id, lot):
    """Take the lot's deposit from the user's balance and store it as held. Returns the amount."""
    if database.execute("SELECT 1 FROM deposits WHERE lot_id = ? AND user_id = ?", (lot["id"], user_id)).fetchone():
        raise ValueError("You have already paid the deposit for this lot.")
    amount = deposit_amount(lot["start_price"])
    record(database, user_id, DEPOSIT_PAID, -amount, f'Deposit for "{lot["title"]}"', lot["id"])
    database.execute("INSERT INTO deposits (lot_id, user_id, amount) VALUES (?, ?, ?)", (lot["id"], user_id, amount))
    return amount


def reserve_bid(database, user_id, lot, bid_amount):
    """Increase the bidder's held funds to cover their full current maximum bid."""
    deposit = database.execute(
        "SELECT * FROM deposits WHERE lot_id = ? AND user_id = ? AND status = 'held'",
        (lot["id"], user_id),
    ).fetchone()
    if deposit is None:
        raise ValueError(f"Pay the {money(deposit_amount(lot['start_price']))} deposit before bidding on this lot.")
    target = round(float(bid_amount), 2)
    difference = round(target - deposit["amount"], 2)
    if difference > 0:
        record(database, user_id, DEPOSIT_PAID, -difference,
               f'Bid reserve for "{lot["title"]}"', lot["id"])
        database.execute("UPDATE deposits SET amount = ? WHERE id = ?", (target, deposit["id"]))
    return target


def release_bid_reserve(database, lot, user_id):
    """Release a previous leader's excess reserve, retaining their entry deposit."""
    deposit = database.execute(
        "SELECT * FROM deposits WHERE lot_id = ? AND user_id = ? AND status = 'held'",
        (lot["id"], user_id),
    ).fetchone()
    if deposit is not None:
        retained = deposit_amount(lot["start_price"])
        released = round(deposit["amount"] - retained, 2)
        if released > 0:
            record(database, user_id, DEPOSIT_RETURNED, released,
                   f'Bid reserve released after being outbid: "{lot["title"]}"', lot["id"])
            database.execute("UPDATE deposits SET amount = ? WHERE id = ?", (retained, deposit["id"]))


def _return(database, deposit, title, reason):
    record(database, deposit["user_id"], DEPOSIT_RETURNED, deposit["amount"],
           f'{reason}: "{title}"', deposit["lot_id"])
    database.execute("UPDATE deposits SET status = 'returned' WHERE id = ?", (deposit["id"],))


def settle_lot(database, lot, winner_id, reason="Lot closed", winning_amount=None):
    """Close out a lot's deposits and pay the seller.

    The winner's held funds are applied: the winning amount goes to the seller as a sale payout,
    and anything held above it goes back to the winner. All other held deposits are returned.
    Returns the payout amount (0 when nothing was sold).
    """
    held = database.execute("SELECT * FROM deposits WHERE lot_id = ? AND status = 'held'", (lot["id"],)).fetchall()
    payout = 0.0
    for deposit in held:
        if deposit["user_id"] == winner_id:
            database.execute("UPDATE deposits SET status = 'applied' WHERE id = ?", (deposit["id"],))
            target = deposit["amount"] if winning_amount is None else round(float(winning_amount), 2)
            payout = round(min(deposit["amount"], target), 2)
            extra = round(deposit["amount"] - payout, 2)
            if extra > 0:
                record(database, winner_id, DEPOSIT_RETURNED, extra,
                       f'Unused reserve returned: "{lot["title"]}"', lot["id"])
            if payout > 0:
                record(database, lot["seller_id"], SALE_PAYOUT, payout, f'Sale of "{lot["title"]}"', lot["id"])
        else:
            _return(database, deposit, lot["title"], reason)
    return payout


def sale_payout(database, lot_id):
    """Amount the seller received for a lot, or None if there was no payout."""
    row = database.execute("SELECT SUM(amount) FROM wallet_transactions WHERE lot_id = ? AND kind = ?",
                           (lot_id, SALE_PAYOUT)).fetchone()
    return row[0]


def remove_lot_deposits(database, lot, reason):
    """Refund held deposits and delete all deposit rows so the lot can be deleted."""
    held = database.execute("SELECT * FROM deposits WHERE lot_id = ? AND status = 'held'", (lot["id"],)).fetchall()
    for deposit in held:
        _return(database, deposit, lot["title"], reason)
    database.execute("DELETE FROM deposits WHERE lot_id = ?", (lot["id"],))


def user_deposits(database, user_id):
    """The user's deposits with lot titles, newest first, plus the total still held."""
    rows = database.execute(
        "SELECT deposits.lot_id, deposits.amount, deposits.status, lots.title FROM deposits "
        "JOIN lots ON lots.id = deposits.lot_id WHERE deposits.user_id = ? ORDER BY deposits.id DESC",
        (user_id,),
    ).fetchall()
    return rows, round(sum(row["amount"] for row in rows if row["status"] == "held"), 2)


def history(database, user_id, limit=100):
    """Newest history rows first."""
    return database.execute(
        "SELECT id, kind, amount, balance_after, lot_id, description, created_at "
        "FROM wallet_transactions WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
