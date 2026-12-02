"""Automatic bidding, reserve price, Buy now, condition, sorting and pages, questions, hand-over,
reports, reminders, views, privacy of names, log-in limit and password reset."""
from datetime import datetime, timedelta, timezone

import mailer
from test_deposits import add_lot, add_user, balance, client, db, login_as, post  # noqa: F401


def history_matches(*users):
    with db() as connection:
        for user in users:
            total = connection.execute("SELECT COALESCE(SUM(amount), 0) FROM wallet_transactions WHERE user_id = ?",
                                       (user,)).fetchone()[0]
            assert round(total, 2) == round(balance(user), 2)


def funded(client, email, amount=500):
    user = add_user(email)
    login_as(client, user)
    post(client, "/wallet/top-up", {"amount": str(amount)})
    return user


def bid(client, user, lot, amount, maximum=None):
    login_as(client, user)
    with db() as connection:
        paid = connection.execute("SELECT 1 FROM deposits WHERE lot_id = ? AND user_id = ?", (lot, user)).fetchone()
    if not paid:
        post(client, f"/lots/{lot}/deposit")
    form = {"amount": str(amount)}
    if maximum is not None:
        form["max_amount"] = str(maximum)
    return post(client, f"/lots/{lot}/bid", form, follow_redirects=True)


def top(lot):
    with db() as connection:
        return connection.execute("SELECT bidder_id, amount FROM bids WHERE lot_id = ? ORDER BY amount DESC, id LIMIT 1",
                                  (lot,)).fetchone()


def set_lot(lot, **values):
    with db() as connection:
        for column, value in values.items():
            connection.execute(f"UPDATE lots SET {column} = ? WHERE id = ?", (value, lot))


def expire(client, lot):
    set_lot(lot, closes_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    client.get("/")


# ---------- automatic bidding

def test_automatic_bid_answers_a_lower_manual_bid(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, start_price=100)       # bid step 5
    alice, bob = funded(client, "alice@example.com"), funded(client, "bob@example.com")
    bid(client, alice, lot, 100, maximum=150)
    assert top(lot) == (alice, 100)
    page = bid(client, bob, lot, 120).get_data(as_text=True)
    assert "automatic bid is higher" in page
    assert top(lot) == (alice, 125)               # one step above Bob, Alice still leads
    assert balance(alice) == 350 and balance(bob) == 490   # Alice holds her maximum, Bob only the deposit
    history_matches(alice, bob)


def test_higher_maximum_wins_at_one_step_above_the_other(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, start_price=100)
    alice, bob = funded(client, "alice@example.com"), funded(client, "bob@example.com")
    bid(client, alice, lot, 100, maximum=150)
    bid(client, bob, lot, 105, maximum=200)
    assert top(lot) == (bob, 155)
    with db() as connection:
        active = dict(connection.execute("SELECT user_id, active FROM auto_bids WHERE lot_id = ?", (lot,)).fetchall())
        notes = [row[0] for row in connection.execute("SELECT message FROM notifications WHERE user_id = ?", (alice,))]
    assert active == {alice: 0, bob: 1} and any("outbid" in note for note in notes)
    assert balance(alice) == 490                 # Alice was outbid: only her 10 deposit stays held
    expire(client, lot)
    # Bob held 200 but wins at 155: the seller gets 155 and Bob gets the unused 45 back.
    assert balance(seller) == 155 and balance(bob) == 345 and balance(alice) == 500
    history_matches(alice, bob, seller)


def test_equal_maximums_go_to_the_earlier_bidder(client):
    lot = add_lot(add_user("seller@example.com"), start_price=100)
    alice, bob = funded(client, "alice@example.com"), funded(client, "bob@example.com")
    bid(client, alice, lot, 100, maximum=150)
    bid(client, bob, lot, 105, maximum=150)
    assert top(lot) == (alice, 150)


def test_automatic_maximum_must_cover_the_bid_and_the_wallet(client):
    lot = add_lot(add_user("seller@example.com"), start_price=100)
    alice = funded(client, "alice@example.com", 120)
    assert b"at least your bid" in bid(client, alice, lot, 110, maximum=105).data
    assert b"Not enough balance" in bid(client, alice, lot, 100, maximum=400).data
    assert top(lot) is None


# ---------- reserve price and buy now

def test_reserve_price_not_met_means_no_sale(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, start_price=100)
    set_lot(lot, reserve_price=150)
    alice = funded(client, "alice@example.com")
    bid(client, alice, lot, 120)
    login_as(client, alice)
    assert "not met yet" in client.get(f"/lots/{lot}").get_data(as_text=True)
    assert "150\u00a0₸" not in client.get(f"/lots/{lot}").get_data(as_text=True)   # the reserve amount stays hidden
    expire(client, lot)
    with db() as connection:
        assert connection.execute("SELECT status FROM lots WHERE id = ?", (lot,)).fetchone()[0] == "unsold"
    assert balance(alice) == 500 and balance(seller) == 0
    assert "below the seller's reserve" in client.get(f"/lots/{lot}").get_data(as_text=True)


def test_reserve_price_met_sells_normally(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, start_price=100)
    set_lot(lot, reserve_price=110)
    alice = funded(client, "alice@example.com")
    bid(client, alice, lot, 115)
    expire(client, lot)
    assert balance(seller) == 115


def test_buy_now_closes_the_lot_and_pays_the_seller(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, start_price=100)
    set_lot(lot, buy_now_price=180)
    alice, bob = funded(client, "alice@example.com"), funded(client, "bob@example.com")
    bid(client, alice, lot, 100)
    assert b"Use Buy now instead" in bid(client, bob, lot, 190).data
    login_as(client, bob)
    page = post(client, f"/lots/{lot}/buy-now", follow_redirects=True).get_data(as_text=True)
    assert "You bought" in page
    with db() as connection:
        status, deal = connection.execute("SELECT status, deal_status FROM lots WHERE id = ?", (lot,)).fetchone()
    assert (status, deal) == ("closed", "pending") and top(lot) == (bob, 180)
    assert balance(seller) == 180 and balance(bob) == 320 and balance(alice) == 500
    assert b"not active" in post(client, f"/lots/{lot}/buy-now", follow_redirects=True).data
    history_matches(alice, bob, seller)


def test_lot_form_validates_reserve_buy_now_and_condition(client):
    login_as(client, add_user("seller@example.com"))
    closes = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    form = {"title": "Desk", "description": "Oak", "start_price": "50", "bid_step": "5", "closes_at": closes,
            "category": "home", "item_condition": "like_new"}
    assert b"reserve price must be higher" in post(client, "/lots/new", {**form, "reserve_price": "40"},
                                                   follow_redirects=True).data
    assert b"cannot be lower than the reserve" in post(client, "/lots/new", {**form, "reserve_price": "90",
                                                     "buy_now_price": "80"}, follow_redirects=True).data
    assert b"condition from the list" in post(client, "/lots/new", {**form, "item_condition": "broken"},
                                              follow_redirects=True).data
    post(client, "/lots/new", {**form, "reserve_price": "70", "buy_now_price": "120"})
    with db() as connection:
        assert connection.execute("SELECT item_condition, reserve_price, buy_now_price FROM lots").fetchall() == \
            [("like_new", 70.0, 120.0)]


# ---------- home page

def test_sorting_condition_filter_and_pages(client):
    seller = add_user("seller@example.com")
    for number in range(14):
        lot = add_lot(seller, start_price=10 + number, title=f"Item {number:02d}")
        set_lot(lot, item_condition="new" if number % 2 else "used")
    cheap_first = client.get("/?sort=price_asc").get_data(as_text=True)
    assert cheap_first.index("Item 00") < cheap_first.index("Item 05") and "Item 13" not in cheap_first  # page 1 of 2
    assert "Item 13" in client.get("/?sort=price_asc&page=2").get_data(as_text=True)
    expensive = client.get("/?sort=price_desc").get_data(as_text=True)
    assert expensive.index("Item 13") < expensive.index("Item 12")
    new_only = client.get("/?condition=new").get_data(as_text=True)
    assert "Item 01" in new_only and "Item 00" not in new_only and "7 lots found" in new_only


# ---------- questions, hand-over, reports

def test_questions_and_answers(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, title="Bike")
    alice = add_user("alice@example.com")
    login_as(client, alice)
    post(client, f"/lots/{lot}/questions", {"question": "Does it come with a lock?"})
    login_as(client, seller)
    assert post(client, f"/lots/{lot}/questions", {"question": "Self question"}, follow_redirects=True) \
        .data.count(b"cannot ask") == 1
    with db() as connection:
        qid = connection.execute("SELECT id FROM lot_questions").fetchone()[0]
    login_as(client, alice)
    assert post(client, f"/questions/{qid}/answer", {"answer": "No"}).status_code == 403
    login_as(client, seller)
    post(client, f"/questions/{qid}/answer", {"answer": "Yes, a D-lock."})
    page = client.get(f"/lots/{lot}").get_data(as_text=True)
    assert "Does it come with a lock?" in page and "Yes, a D-lock." in page


def test_hand_over_steps_are_in_order_and_by_the_right_person(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, start_price=100)
    alice = funded(client, "alice@example.com")
    bid(client, alice, lot, 100)
    expire(client, lot)
    login_as(client, alice)
    assert post(client, f"/lots/{lot}/deal", {"step": "sent"}).status_code == 403
    assert b"not available" in post(client, f"/lots/{lot}/deal", {"step": "received"}, follow_redirects=True).data
    login_as(client, seller)
    post(client, f"/lots/{lot}/deal", {"step": "sent"})
    login_as(client, alice)
    post(client, f"/lots/{lot}/deal", {"step": "received"})
    with db() as connection:
        assert connection.execute("SELECT deal_status FROM lots WHERE id = ?", (lot,)).fetchone()[0] == "received"


def test_reports_reach_the_admin_once(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, title="Odd item")
    alice = add_user("alice@example.com")
    login_as(client, alice)
    post(client, f"/lots/{lot}/report", {"reason": "fake", "details": "Stock photo"})
    assert b"already reported" in post(client, f"/lots/{lot}/report", {"reason": "fake"}, follow_redirects=True).data
    login_as(client, add_user("admin@example.com", role="admin"))
    page = client.get("/admin").get_data(as_text=True)
    assert "Odd item" in page and "Stock photo" in page and "1 open" in page
    with db() as connection:
        rid = connection.execute("SELECT id FROM lot_reports").fetchone()[0]
    post(client, "/admin", {"action": "dismiss_report", "report_id": str(rid)})
    assert "0 open" in client.get("/admin").get_data(as_text=True)


# ---------- reminders, views, privacy

def test_ending_soon_reminder_is_sent_once(client):
    lot = add_lot(add_user("seller@example.com"), title="Clock")
    alice = add_user("alice@example.com")
    login_as(client, alice)
    post(client, f"/lots/{lot}/favorite")
    set_lot(lot, closes_at=(datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat())
    client.get("/"); client.get("/")
    with db() as connection:
        notes = [row[0] for row in connection.execute("SELECT message FROM notifications WHERE user_id = ?", (alice,))]
    assert notes.count("'Clock' ends in less than an hour.") == 1


def test_views_count_once_per_session_and_not_for_the_seller(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller)
    login_as(client, seller)
    client.get(f"/lots/{lot}")
    login_as(client, add_user("alice@example.com"))
    client.get(f"/lots/{lot}"); client.get(f"/lots/{lot}")
    with db() as connection:
        assert connection.execute("SELECT views FROM lots WHERE id = ?", (lot,)).fetchone()[0] == 1


def test_bid_history_shows_names_not_emails(client):
    lot = add_lot(add_user("seller@example.com"), start_price=10)
    alice = funded(client, "alice@example.com")
    bid(client, alice, lot, 10)
    login_as(client, add_user("viewer@example.com"))
    page = client.get(f"/lots/{lot}").get_data(as_text=True)
    assert "a***@e***.com" in page and "alice@example.com" not in page
    login_as(client, add_user("admin@example.com", role="admin"))
    assert "alice@example.com" in client.get(f"/lots/{lot}").get_data(as_text=True)


# ---------- log-in limit and password reset

def test_login_pauses_after_five_wrong_passwords(client):
    add_user("me@example.com")
    for _ in range(5):
        post(client, "/login", {"email": "me@example.com", "password": "wrong-password"})
    response = post(client, "/login", {"email": "me@example.com", "password": "password-123"})
    assert response.status_code == 429 and b"Too many failed attempts" in response.data


def test_password_reset_link_works_once(client):
    add_user("me@example.com")
    mailer.outbox.clear()
    page = post(client, "/forgot-password", {"email": "me@example.com"}, follow_redirects=True).data
    post(client, "/forgot-password", {"email": "nobody@example.com"})
    assert b"If that email has an account" in page and len(mailer.outbox) == 1
    link = mailer.outbox[0]["body"].split("\n")[1]
    path = link[link.index("/reset-password/"):]
    assert b"at least 8" in post(client, path, {"password": "short"}, follow_redirects=True).data
    post(client, path, {"password": "brand-new-pass"})
    assert post(client, "/login", {"email": "me@example.com", "password": "brand-new-pass"}).status_code == 302
    assert b"invalid or has expired" in client.get(path, follow_redirects=True).data
