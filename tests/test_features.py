"""Photos and categories, favorites, seller ratings, seller pages, payouts, My sales and admin statistics."""
from datetime import datetime, timedelta, timezone
import io

import pytest

from app import app as flask_app
from test_deposits import add_lot, add_user, balance, client, db, login_as, post  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


@pytest.fixture
def uploads(tmp_path):
    folder = tmp_path / "uploads"
    flask_app.config["UPLOAD_FOLDER"] = str(folder)
    yield folder


def closing():
    return (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")


def lot_form(**extra):
    form = {"title": "Phone", "description": "Nice", "start_price": "10", "bid_step": "1",
            "closes_at": closing(), "category": "electronics", "csrf_token": "test-token"}
    form.update(extra)
    return form


def expire(lot):
    with db() as connection:
        connection.execute("UPDATE lots SET closes_at = ? WHERE id = ?",
                           ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), lot))


def sell(client, seller, buyer, amount=100, start=100, title="Lamp"):
    """A lot that closes with buyer as the winner at amount."""
    lot = add_lot(seller, start_price=start, title=title)
    login_as(client, buyer)
    post(client, f"/lots/{lot}/deposit")
    post(client, f"/lots/{lot}/bid", {"amount": str(amount)})
    expire(lot)
    client.get("/")
    return lot


def test_create_lot_with_category_and_photo(client, uploads):
    login_as(client, add_user("seller@example.com"))
    client.post("/lots/new", data={**lot_form(), "photo": (io.BytesIO(PNG), "p.png")},
                content_type="multipart/form-data")
    with db() as connection:
        lot_id, category, photo = connection.execute("SELECT id, category, photo FROM lots").fetchone()
    assert category == "electronics" and photo.endswith(".png") and (uploads / photo).exists()
    assert client.get(f"/uploads/{photo}").data == PNG
    assert client.get("/uploads/../app.py").status_code == 404
    assert b"Electronics" in client.get(f"/lots/{lot_id}").data


def test_bad_photos_and_categories_are_rejected(client, uploads):
    login_as(client, add_user("seller@example.com"))
    page = client.post("/lots/new", data={**lot_form(), "photo": (io.BytesIO(b"not an image"), "x.png")},
                       content_type="multipart/form-data", follow_redirects=True).data
    assert b"JPEG, PNG, GIF or WebP" in page
    big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (3 * 1024 * 1024)
    page = client.post("/lots/new", data={**lot_form(), "photo": (io.BytesIO(big), "b.png")},
                       content_type="multipart/form-data", follow_redirects=True).data
    assert b"3 MB" in page
    assert b"listed categories" in post(client, "/lots/new", lot_form(category="cars"), follow_redirects=True).data
    with db() as connection:
        assert connection.execute("SELECT COUNT(*) FROM lots").fetchone()[0] == 0


def test_gallery_adds_removes_and_cancelling_deletes_every_photo(client, uploads):
    login_as(client, add_user("seller@example.com"))
    client.post("/lots/new", data={**lot_form(), "photos": [(io.BytesIO(PNG), "a.png"), (io.BytesIO(JPG), "b.jpg")]},
                content_type="multipart/form-data")
    with db() as connection:
        lot_id, cover = connection.execute("SELECT id, photo FROM lots").fetchone()
        photos = connection.execute("SELECT id, name FROM lot_photos ORDER BY position").fetchall()
    assert len(photos) == 2 and cover == photos[0][1] and cover.endswith(".png")
    # Remove the cover and add one more: the next photo becomes the cover.
    client.post(f"/lots/{lot_id}/edit", data={**lot_form(category="books"), "remove_photos": str(photos[0][0]),
                                              "photos": (io.BytesIO(PNG), "c.png")}, content_type="multipart/form-data")
    with db() as connection:
        category, cover = connection.execute("SELECT category, photo FROM lots").fetchone()
        names = [row[0] for row in connection.execute("SELECT name FROM lot_photos ORDER BY position")]
    assert category == "books" and cover == photos[1][1] and len(names) == 2 and not (uploads / photos[0][1]).exists()
    too_many = [(io.BytesIO(PNG), f"{n}.png") for n in range(4)]
    page = client.post(f"/lots/{lot_id}/edit", data={**lot_form(), "photos": too_many},
                       content_type="multipart/form-data", follow_redirects=True).data
    assert b"up to 5 photos" in page
    post(client, f"/lots/{lot_id}/cancel")
    assert not any((uploads / name).exists() for name in names)


def test_home_filters_by_category_and_time_left(client):
    seller = add_user("seller@example.com")
    with db() as connection:
        soon = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        later = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
        for title, category, closes in (("Radio", "electronics", soon), ("Novel", "books", later)):
            connection.execute("INSERT INTO lots (seller_id, title, description, start_price, bid_step, current_price, "
                               "closes_at, category) VALUES (?, ?, 'd', 5, 1, 5, ?, ?)", (seller, title, closes, category))
    page = client.get("/?category=books").get_data(as_text=True)
    assert "Novel" in page and "Radio" not in page
    page = client.get("/?timing=express").get_data(as_text=True)
    assert "Radio" in page and "Novel" not in page
    assert b"Unknown category" in client.get("/?category=cars", follow_redirects=True).data


def test_favorites_toggle_and_list(client):
    seller, user = add_user("seller@example.com"), add_user("fan@example.com")
    lot = add_lot(seller, title="Teapot")
    login_as(client, user)
    assert b"Saved to your favorites" in post(client, f"/lots/{lot}/favorite", follow_redirects=True).data
    assert b"Teapot" in client.get("/favorites").data
    post(client, f"/lots/{lot}/favorite", {"next": "https://evil.example/"})
    assert b"Teapot" not in client.get("/favorites").data
    assert post(client, "/lots/999/favorite").status_code == 404
    login_as(client, add_user("admin@example.com", role="admin"))
    assert client.get("/favorites").status_code == 403


def test_winner_is_paid_out_to_seller_and_notified(client):
    seller, buyer = add_user("seller@example.com"), add_user("buyer@example.com", balance=200)
    lot = sell(client, seller, buyer, amount=120)
    assert balance(seller) == 120 and balance(buyer) == 80
    with db() as connection:
        kinds = connection.execute("SELECT kind, amount FROM wallet_transactions WHERE user_id = ?", (seller,)).fetchall()
        notes = [row[0] for row in connection.execute("SELECT notification_type FROM notifications")]
    assert kinds == [("sale_payout", 120.0)] and "auction_won" in notes and "auction_closed" in notes
    login_as(client, seller)
    page = client.get("/my-sales").get_data(as_text=True)
    assert "Lamp" in page and "+120\u00a0₸" in page and "buyer@example.com" in page
    assert "120\u00a0₸ was paid to your wallet" in client.get(f"/lots/{lot}").get_data(as_text=True)


def test_only_the_winner_rates_once_and_it_shows_on_the_seller_page(client):
    with db() as connection:
        seller = connection.execute("INSERT INTO users (email, password_hash, role, first_name, last_name) "
                                    "VALUES ('s@example.com', 'x', 'user', 'Aigerim', 'Karimova')").lastrowid
    buyer, other = add_user("buyer@example.com", balance=200), add_user("other@example.com", balance=200)
    lot = sell(client, seller, buyer)
    login_as(client, other)
    assert b"Only the winner" in post(client, f"/lots/{lot}/rate", {"stars": "1"}, follow_redirects=True).data
    login_as(client, buyer)
    assert b"after confirming" in post(client, f"/lots/{lot}/rate", {"stars": "4"}, follow_redirects=True).data
    login_as(client, seller)
    post(client, f"/lots/{lot}/deal", {"step": "sent"})
    login_as(client, buyer)
    post(client, f"/lots/{lot}/deal", {"step": "received"})
    assert b"Choose from 1 to 5" in post(client, f"/lots/{lot}/rate", {"stars": "9"}, follow_redirects=True).data
    assert b"review was published" in post(client, f"/lots/{lot}/rate", {"stars": "4", "comment": "Great lamp"},
                                           follow_redirects=True).data
    assert b"Only the winner" in post(client, f"/lots/{lot}/rate", {"stars": "5"}, follow_redirects=True).data
    page = client.get(f"/users/{seller}").get_data(as_text=True)
    assert "Aigerim K." in page and "Great lamp" in page and "4.0" in page and "s@example.com" not in page
    assert client.get("/users/999").status_code == 404


def test_admin_statistics_and_ledger_check(client):
    seller, buyer = add_user("seller@example.com"), add_user("buyer@example.com")
    login_as(client, buyer)
    post(client, "/wallet/top-up", {"amount": "200"})   # through the wallet, so the history matches
    sell(client, seller, buyer, amount=150)
    login_as(client, add_user("admin@example.com", role="admin"))
    page = client.get("/admin").get_data(as_text=True)
    assert "Sales volume" in page and "150\u00a0₸" in page and "Ledger check passed" in page
    with db() as connection:
        connection.execute("UPDATE users SET balance = balance + 1 WHERE id = ?", (buyer,))
    assert "1 wallet does not match its history" in client.get("/admin").get_data(as_text=True)
