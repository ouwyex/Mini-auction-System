"""Favorites, seller ratings and public seller statistics. Helpers never commit."""


def is_favorite(database, user_id, lot_id):
    return database.execute("SELECT 1 FROM favorites WHERE user_id = ? AND lot_id = ?",
                            (user_id, lot_id)).fetchone() is not None


def toggle_favorite(database, user_id, lot_id):
    """Save or unsave a lot. Returns True when it is now saved."""
    if is_favorite(database, user_id, lot_id):
        database.execute("DELETE FROM favorites WHERE user_id = ? AND lot_id = ?", (user_id, lot_id))
        return False
    database.execute("INSERT INTO favorites (user_id, lot_id) VALUES (?, ?)", (user_id, lot_id))
    return True


def favorite_ids(database, user_id):
    if not user_id:
        return set()
    return {row[0] for row in database.execute("SELECT lot_id FROM favorites WHERE user_id = ?", (user_id,))}


def lot_winner_id(database, lot):
    """Bidder who won a lot sold for money; None for active, unsold or swapped lots."""
    if lot["status"] != "closed":
        return None
    if database.execute("SELECT 1 FROM swap_offers WHERE lot_id = ? AND status = 'accepted'", (lot["id"],)).fetchone():
        return None
    row = database.execute("SELECT bidder_id FROM bids WHERE lot_id = ? ORDER BY amount DESC, id ASC LIMIT 1",
                           (lot["id"],)).fetchone()
    return row["bidder_id"] if row else None


def rating_for_lot(database, lot_id):
    return database.execute("SELECT * FROM seller_ratings WHERE lot_id = ?", (lot_id,)).fetchone()


def can_rate(database, lot, user_id):
    """Only the winner of a lot sold for money, after confirming they received it, and only once."""
    return (bool(user_id) and lot_winner_id(database, lot) == user_id and lot["deal_status"] == "received"
            and rating_for_lot(database, lot["id"]) is None)


def add_rating(database, lot, user_id, stars, comment):
    if not can_rate(database, lot, user_id):
        raise ValueError("Only the winner of this lot can rate the seller, once, after confirming they received it.")
    try:
        stars = int(stars)
    except (TypeError, ValueError):
        stars = 0
    if not 1 <= stars <= 5:
        raise ValueError("Choose from 1 to 5 stars.")
    comment = (comment or "").strip()
    if len(comment) > 500:
        raise ValueError("The review must be 500 characters or fewer.")
    database.execute("INSERT INTO seller_ratings (lot_id, rater_id, seller_id, stars, comment) VALUES (?, ?, ?, ?, ?)",
                     (lot["id"], user_id, lot["seller_id"], stars, comment or None))


def seller_stats(database, seller_id):
    row = database.execute("SELECT COUNT(*) AS count, AVG(stars) AS average FROM seller_ratings WHERE seller_id = ?",
                           (seller_id,)).fetchone()
    sold = database.execute(
        "SELECT COUNT(*) FROM lots WHERE seller_id = ? AND status = 'closed' AND EXISTS "
        "(SELECT 1 FROM bids WHERE bids.lot_id = lots.id) AND NOT EXISTS "
        "(SELECT 1 FROM swap_offers WHERE swap_offers.lot_id = lots.id AND swap_offers.status = 'accepted')",
        (seller_id,)).fetchone()[0]
    return {"count": row["count"], "average": round(row["average"], 1) if row["average"] else None, "sold": sold}


def seller_reviews(database, seller_id, limit=20):
    return database.execute(
        "SELECT seller_ratings.*, lots.title AS lot_title, users.first_name, users.last_name, users.email "
        "FROM seller_ratings JOIN lots ON lots.id = seller_ratings.lot_id "
        "JOIN users ON users.id = seller_ratings.rater_id WHERE seller_ratings.seller_id = ? "
        "ORDER BY seller_ratings.id DESC LIMIT ?", (seller_id, limit)).fetchall()
