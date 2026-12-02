"""Fill the local database with repeatable data for a classroom demo."""
from datetime import datetime, timedelta, timezone
import sqlite3

from werkzeug.security import generate_password_hash

import social
import swaps
import wallet
from db import DATABASE, ensure_schema


def seed(database_path=DATABASE):
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    ensure_schema(connection)
    # Seed data is resettable demo content; this is not used by the migration.
    connection.execute("DELETE FROM notifications")
    connection.execute("DELETE FROM swap_offers")
    connection.execute("DELETE FROM deposits")
    connection.execute("DELETE FROM wallet_transactions")
    connection.execute("DELETE FROM bids")
    connection.execute("DELETE FROM lots")
    connection.execute("DELETE FROM users")
    accounts = [("admin@example.com", "admin-demo", "admin")] + [
        (f"user{i}@example.com", "user-demo", "user") for i in range(1, 5)
    ]
    ids = {}
    names = {"admin@example.com": ("Admin", "Demo"), "user1@example.com": ("Aigerim", "Karimova"),
             "user2@example.com": ("Daniyar", "Seitkali"), "user3@example.com": ("Madina", "Omarova"),
             "user4@example.com": ("Arman", "Bekov")}
    for email, password, role in accounts:
        cursor = connection.execute(
            "INSERT INTO users (email, password_hash, role, first_name, last_name) VALUES (?, ?, ?, ?, ?)",
            (email, generate_password_hash(password), role, *names[email]),
        )
        ids[email] = cursor.lastrowid
        if role == "user":
            wallet.top_up(connection, cursor.lastrowid, 250_000)

    now = datetime.now(timezone.utc)
    sample_lots = [
        ("Vintage camera", "A working film camera in good condition.", 22_500, 2_500, 1, 2, "electronics"),
        ("Desk lamp", "Adjustable metal desk lamp.", 9_000, 1_000, 2, 3, "home"),
        ("Vinyl record set", "Five classic jazz records.", 15_000, 1_500, 1, 4, "books"),
        ("Mountain backpack", "A sturdy 40 litre hiking pack.", 12_500, 1_250, 2, -2, "sports"),
        ("Mechanical keyboard", "Compact keyboard with tactile switches.", 25_000, 2_500, 3, -3, "electronics"),
        ("Board game bundle", "A family game night collection.", 6_000, 500, 4, 4, "kids"),
    ]
    lot_ids = []
    for title, description, price, step, seller_num, day_offset, category in sample_lots:
        cursor = connection.execute(
            "INSERT INTO lots (seller_id, title, description, start_price, bid_step, current_price, closes_at, status, "
            "category) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ids[f"user{seller_num}@example.com"], title, description, price, step, price,
             (now + timedelta(days=day_offset)).isoformat(), "active", category),
        )
        lot_ids.append(cursor.lastrowid)

    # One active lot with bids, one expired lot with bids, and one expired unsold lot.
    # Every bidder pays the lot's deposit first, exactly like a real user would.
    bid_rows = [(0, 2, 25_000), (0, 3, 27_500), (3, 1, 13_750), (3, 3, 15_000)]
    for lot_index, bidder_num, amount in bid_rows:
        lot_id = lot_ids[lot_index]
        bidder_id = ids[f"user{bidder_num}@example.com"]
        lot = connection.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
        if not connection.execute("SELECT 1 FROM deposits WHERE lot_id = ? AND user_id = ?", (lot_id, bidder_id)).fetchone():
            wallet.pay_deposit(connection, bidder_id, lot)
        # Same money rules as a real bid: hold the full bid, release the previous leader's extra reserve.
        previous = connection.execute("SELECT bidder_id FROM bids WHERE lot_id = ? ORDER BY amount DESC, id LIMIT 1",
                                      (lot_id,)).fetchone()
        wallet.reserve_bid(connection, bidder_id, lot, amount)
        if previous and previous["bidder_id"] != bidder_id:
            wallet.release_bid_reserve(connection, lot, previous["bidder_id"])
        connection.execute("INSERT INTO bids (lot_id, bidder_id, amount) VALUES (?, ?, ?)", (lot_id, bidder_id, amount))
        connection.execute("UPDATE lots SET current_price = ? WHERE id = ?", (amount, lot_id))

    # Condition for every lot, a hidden reserve on the records and Buy now prices on two lots.
    for lot_index, condition in enumerate(("good", "like_new", "used", "good", "new", "like_new")):
        connection.execute("UPDATE lots SET item_condition = ? WHERE id = ?", (condition, lot_ids[lot_index]))
    connection.execute("UPDATE lots SET reserve_price = ? WHERE id = ?", (22_500, lot_ids[2]))
    connection.execute("UPDATE lots SET buy_now_price = ? WHERE id = ?", (17_500, lot_ids[1]))
    connection.execute("UPDATE lots SET buy_now_price = ? WHERE id = ?", (12_500, lot_ids[5]))
    connection.execute(
        "INSERT INTO lot_questions (lot_id, asker_id, question, answer, answered_at) "
        "VALUES (?, ?, 'Does the camera come with a lens?', 'Yes, a 50 mm f/1.8 lens and a strap.', CURRENT_TIMESTAMP)",
        (lot_ids[0], ids["user4@example.com"]))
    connection.execute("INSERT INTO lot_questions (lot_id, asker_id, question) VALUES (?, ?, ?)",
                       (lot_ids[1], ids["user1@example.com"], "What kind of bulb does it take?"))

    # Two lots accept item swaps; the board game bundle already has one pending offer from user1.
    for lot_index in (1, 5):
        connection.execute("UPDATE lots SET accepts_swaps = 1 WHERE id = ?", (lot_ids[lot_index],))
    swap_lot = connection.execute("SELECT * FROM lots WHERE id = ?", (lot_ids[5],)).fetchone()
    swaps.create_offer(connection, swap_lot, ids["user1@example.com"], "Chess set",
                       "Wooden chess set with all pieces, lightly used.", 7_500)
    connection.commit()

    # Close the two expired lots now (pays the backpack seller), then add a review and a few favorites.
    from app import close_expired_lots
    close_expired_lots(connection)
    # The backpack's hand-over is finished, so its buyer could leave a review.
    connection.execute("UPDATE lots SET deal_status = 'received' WHERE id = ?", (lot_ids[3],))
    backpack = connection.execute("SELECT * FROM lots WHERE id = ?", (lot_ids[3],)).fetchone()
    social.add_rating(connection, backpack, ids["user3@example.com"], 5,
                      "Exactly as described and handed over the same day.")
    for user, lot_index in (("user1@example.com", 1), ("user1@example.com", 2), ("user2@example.com", 0)):
        social.toggle_favorite(connection, ids[user], lot_ids[lot_index])
    connection.commit()
    connection.close()
    print("Seeded 1 admin, 4 users (250 000 KZT wallet top-up each), 6 lots, 4 bids, 1 sale with a review, "
          "favorites and 1 swap offer.")
    print("Demo passwords: admin-demo and user-demo.")


if __name__ == "__main__":
    seed()
