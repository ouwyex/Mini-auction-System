"""Bidding rules: manual bids, automatic bids (proxy bidding), reserve price and "Buy now".

Automatic bidding works like on eBay. A bidder may give a maximum. The site then bids for them
one step above any rival, never above their maximum. When two maximums compete, the higher one
wins at one step above the other (capped at the winner's maximum); a tie goes to the earlier bid.

Money: a bidder's held funds always cover their bid, or their maximum when they set one, so an
automatic bid can never fail for lack of money. When someone is no longer leading, their extra
reserve is returned and only the entry deposit stays held until the lot closes.

All helpers run inside the caller's BEGIN IMMEDIATE transaction and never commit.
"""
from currency import money
from datetime import datetime, timedelta, timezone

import notifications
import swaps
import wallet

# FR-02: a bid placed in the last 30 seconds extends the auction by 2 minutes.
SOFT_CLOSE_WINDOW = timedelta(seconds=30)
SOFT_CLOSE_EXTENSION = timedelta(minutes=2)


def winning_bid(database, lot_id):
    """Highest bid on a lot; ties go to the earlier bid. None if there are no bids."""
    return database.execute(
        "SELECT id, bidder_id, amount FROM bids WHERE lot_id = ? ORDER BY amount DESC, id ASC LIMIT 1",
        (lot_id,),
    ).fetchone()


def minimum_bid(database, lot):
    top = winning_bid(database, lot["id"])
    return round(lot["current_price"] + lot["bid_step"], 2) if top else lot["start_price"]


def auto_bid(database, lot_id, user_id):
    """The user's active automatic bid on a lot, or None."""
    return database.execute("SELECT rowid AS rid, * FROM auto_bids WHERE lot_id = ? AND user_id = ? AND active = 1",
                            (lot_id, user_id)).fetchone()


def buy_now_available(database, lot):
    """'Buy now' works while the lot is live and no bid has reached the buy-now price."""
    if lot["status"] != "active" or not lot["buy_now_price"]:
        return False
    top = winning_bid(database, lot["id"])
    return top is None or top["amount"] < lot["buy_now_price"]


def _insert_bid(database, lot_id, user_id, amount):
    database.execute("INSERT INTO bids (lot_id, bidder_id, amount) VALUES (?, ?, ?)",
                     (lot_id, user_id, round(amount, 2)))


def _resolve_automatic_bids(database, lot):
    """Let automatic bids answer each other until nobody can outbid the leader. Returns exhausted users."""
    step = lot["bid_step"]
    exhausted = set()
    while True:
        top = winning_bid(database, lot["id"])
        leader, price = top["bidder_id"], top["amount"]
        own = auto_bid(database, lot["id"], leader)
        leader_max = max(price, own["max_amount"]) if own else price
        rival = database.execute(
            "SELECT rowid AS rid, * FROM auto_bids WHERE lot_id = ? AND active = 1 AND user_id <> ? AND max_amount >= ? "
            "ORDER BY max_amount DESC, created_at ASC, rowid ASC LIMIT 1",
            (lot["id"], leader, round(price + step, 2)),
        ).fetchone()
        if rival is None:
            break
        # Equal maximums: whoever set that maximum first wins.
        rival_first = own is not None and rival["max_amount"] == leader_max and \
            (rival["created_at"], rival["rid"]) < (own["created_at"], own["rid"])
        if rival["max_amount"] > leader_max or rival_first:
            # The rival's maximum is higher: they lead at one step above the old leader's maximum.
            _insert_bid(database, lot["id"], rival["user_id"], min(rival["max_amount"], leader_max + step)
                        if not rival_first else rival["max_amount"])
            database.execute("UPDATE auto_bids SET active = 0 WHERE lot_id = ? AND user_id = ?", (lot["id"], leader))
            exhausted.add(leader)
        else:
            # The leader's maximum covers the rival (ties go to the leader, who was first).
            _insert_bid(database, lot["id"], leader, min(leader_max, rival["max_amount"] + step))
            database.execute("UPDATE auto_bids SET active = 0 WHERE lot_id = ? AND user_id = ?",
                             (lot["id"], rival["user_id"]))
            exhausted.add(rival["user_id"])
    return exhausted


def _finish_round(database, lot, previous_leader, acting_user, exhausted, extended_from):
    """Update the lot, return reserves of everyone not leading, notify outbid users."""
    top = winning_bid(database, lot["id"])
    leader = top["bidder_id"]
    # Automatic bids of people who are not leading can no longer win at this price.
    stale = database.execute("SELECT user_id FROM auto_bids WHERE lot_id = ? AND active = 1 AND user_id <> ? "
                             "AND max_amount < ?", (lot["id"], leader, round(top["amount"] + lot["bid_step"], 2)))
    for row in stale.fetchall():
        exhausted.add(row["user_id"])
    database.execute("UPDATE auto_bids SET active = 0 WHERE lot_id = ? AND user_id <> ? AND max_amount < ?",
                     (lot["id"], leader, round(top["amount"] + lot["bid_step"], 2)))
    holders = database.execute("SELECT user_id FROM deposits WHERE lot_id = ? AND status = 'held' AND user_id <> ?",
                               (lot["id"], leader)).fetchall()
    for row in holders:
        if auto_bid(database, lot["id"], row["user_id"]) is None:
            wallet.release_bid_reserve(database, lot, row["user_id"])
    database.execute("UPDATE lots SET current_price = ?, closes_at = ? WHERE id = ?",
                     (top["amount"], extended_from.isoformat(), lot["id"]))
    outbid = set(exhausted)
    if previous_leader:
        outbid.add(previous_leader)
    outbid.discard(leader)
    outbid.discard(acting_user)
    for user_id in outbid:
        notifications.create_notification(
            database, user_id, f"You have been outbid on '{lot['title']}'. The current bid is {money(top['amount'])}.",
            lot_id=lot["id"], notification_type="outbid")
    return top


def place_bid(database, lot, user_id, amount, max_amount=None, now=None):
    """Place a manual bid, optionally with an automatic maximum.

    The caller has checked that the lot is live, not the bidder's own, and that the deposit is paid.
    Returns a dict: leading (bool), price, extended (bool), outbid_by_auto (bool).
    """
    now = now or datetime.now(timezone.utc)
    amount = round(float(amount), 2)
    previous = winning_bid(database, lot["id"])
    minimum = minimum_bid(database, lot)
    if amount < minimum:
        raise ValueError(f"Bid must be at least {money(minimum)}.")
    if lot["buy_now_price"] and amount >= lot["buy_now_price"] and buy_now_available(database, lot):
        raise ValueError(f"That is at or above the Buy now price of {money(lot['buy_now_price'])}. Use Buy now instead.")
    existing = auto_bid(database, lot["id"], user_id)
    if max_amount is not None:
        max_amount = round(float(max_amount), 2)
        if max_amount < amount:
            raise ValueError("Your automatic maximum must be at least your bid.")
    keep_max = max_amount if max_amount is not None else (existing["max_amount"] if existing else None)
    # Hold enough for the bid, or for the whole maximum, so automatic bids never run out of money.
    wallet.reserve_bid(database, user_id, lot, max(amount, keep_max or 0))
    if max_amount is not None:
        database.execute(
            "INSERT INTO auto_bids (lot_id, user_id, max_amount) VALUES (?, ?, ?) "
            "ON CONFLICT (lot_id, user_id) DO UPDATE SET max_amount = excluded.max_amount, active = 1, "
            "created_at = CURRENT_TIMESTAMP", (lot["id"], user_id, max_amount))
    _insert_bid(database, lot["id"], user_id, amount)
    exhausted = _resolve_automatic_bids(database, lot)
    closes_at = datetime.fromisoformat(lot["closes_at"])
    extended = closes_at - now <= SOFT_CLOSE_WINDOW
    top = _finish_round(database, lot, previous["bidder_id"] if previous else None, user_id, exhausted,
                        closes_at + SOFT_CLOSE_EXTENSION if extended else closes_at)
    leading = top["bidder_id"] == user_id
    if not leading:
        # Outbid straight away by someone's automatic maximum: return this bidder's extra reserve too.
        database.execute("UPDATE auto_bids SET active = 0 WHERE lot_id = ? AND user_id = ?", (lot["id"], user_id))
        wallet.release_bid_reserve(database, lot, user_id)
    return {"leading": leading, "price": top["amount"], "extended": extended, "outbid_by_auto": not leading}


def buy_now(database, lot, user_id):
    """Buy the lot at its Buy now price: pay, close the lot, pay the seller. Returns the price."""
    if not buy_now_available(database, lot):
        raise ValueError("Buy now is no longer available for this lot.")
    price = round(lot["buy_now_price"], 2)
    previous = winning_bid(database, lot["id"])
    if not database.execute("SELECT 1 FROM deposits WHERE lot_id = ? AND user_id = ?", (lot["id"], user_id)).fetchone():
        wallet.pay_deposit(database, user_id, lot)
    wallet.reserve_bid(database, user_id, lot, price)
    _insert_bid(database, lot["id"], user_id, price)
    database.execute("UPDATE auto_bids SET active = 0 WHERE lot_id = ?", (lot["id"],))
    database.execute("UPDATE lots SET current_price = ?, status = 'closed', deal_status = 'pending' WHERE id = ?",
                     (price, lot["id"]))
    payout = wallet.settle_lot(database, lot, user_id, reason="Lot bought with Buy now", winning_amount=price)
    swaps.expire_lot_offers(database, lot)
    if previous and previous["bidder_id"] != user_id:
        notifications.create_notification(
            database, previous["bidder_id"], f"'{lot['title']}' was bought with Buy now. Your deposit was returned.",
            lot_id=lot["id"], notification_type="auction_closed")
    notifications.notify_lot_closed(database, lot, user_id, price, payout)
    return price


def close_lot(database, lot):
    """Close one expired lot: the highest bid wins if it meets the reserve price."""
    top = winning_bid(database, lot["id"])
    reserve = lot["reserve_price"]
    sold = top is not None and (not reserve or top["amount"] >= reserve)
    database.execute("UPDATE lots SET status = ?, deal_status = ? WHERE id = ?",
                     ("closed" if sold else "unsold", "pending" if sold else None, lot["id"]))
    database.execute("UPDATE auto_bids SET active = 0 WHERE lot_id = ?", (lot["id"],))
    winner = top["bidder_id"] if sold else None
    payout = wallet.settle_lot(database, lot, winner, winning_amount=top["amount"] if sold else None)
    swaps.expire_lot_offers(database, lot)
    if top is not None and not sold:
        notifications.create_notification(
            database, top["bidder_id"], f"'{lot['title']}' ended below the seller's reserve price, so it was not sold. "
            "Your deposit was returned.", lot_id=lot["id"], notification_type="auction_closed")
        notifications.create_notification(
            database, lot["seller_id"], f"'{lot['title']}' ended at {money(top['amount'])}, below your reserve price "
            f"of {money(reserve)}, so it was not sold.", lot_id=lot["id"], notification_type="auction_closed")
    else:
        notifications.notify_lot_closed(database, lot, winner, top["amount"] if top else 0, payout)
