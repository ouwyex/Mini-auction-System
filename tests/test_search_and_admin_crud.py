"""Search across lots, sellers and categories, and the admin Create / Update actions."""
import sqlite3

from werkzeug.security import check_password_hash

from app import app as flask_app
from test_app import add_user, client, login, post  # noqa: F401  (client is a pytest fixture)
from test_filter import add_lot


def set_name(user_id, first_name, last_name):
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        connection.execute("UPDATE users SET first_name = ?, last_name = ? WHERE id = ?",
                           (first_name, last_name, user_id))


def add_described_lot(title, description, category="other", seller_id=None):
    lot_id = add_lot(title, 10, seller_id=seller_id)
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        connection.execute("UPDATE lots SET description = ?, category = ? WHERE id = ?",
                           (description, category, lot_id))
    return lot_id


def test_search_finds_lots_by_title_description_seller_and_category(client):
    seller = add_user("aigerim@example.com")
    set_name(seller, "Aigerim", "Karimova")
    add_described_lot("Old radio", "Works well", "electronics", seller_id=seller)
    add_described_lot("Wooden box", "Hand-made from walnut", "home")
    add_described_lot("Tennis racket", "Light frame", "sports")

    by_description = client.get("/?q=walnut").get_data(as_text=True)
    assert "Wooden box" in by_description and "Old radio" not in by_description

    by_seller = client.get("/?q=karimova").get_data(as_text=True)
    assert "Old radio" in by_seller and "Tennis racket" not in by_seller
    assert "Sellers" in by_seller and f"/users/{seller}" in by_seller

    by_category = client.get("/?q=sports").get_data(as_text=True)
    assert "Tennis racket" in by_category and "Wooden box" not in by_category

    # Category names are found in every interface language.
    by_kazakh_category = client.get("/?q=Электроника").get_data(as_text=True)
    assert "Old radio" in by_kazakh_category and "Tennis racket" not in by_kazakh_category


def test_search_never_matches_emails(client):
    seller = add_user("secret-person@example.com")
    set_name(seller, "Dana", "Sultan")
    add_described_lot("Chair", "Simple chair", seller_id=seller)
    html = client.get("/?q=secret-person").get_data(as_text=True)
    assert "No lots match these filters" in html and "Sellers" not in html


def test_admin_can_create_a_member_who_can_then_log_in(client):
    login(client, "admin@example.com", "admin")
    response = post(client, "/admin", {"action": "create_user", "first_name": "Aruzhan", "last_name": "Nur",
                                       "email": "New.Member@Example.com", "password": "temporary-123"})
    assert response.status_code == 302
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        row = connection.execute("SELECT role, password_hash FROM users WHERE email = 'new.member@example.com'"
                                 ).fetchone()
        assert row[0] == "user" and check_password_hash(row[1], "temporary-123")
        assert connection.execute("SELECT COUNT(*) FROM security_events WHERE event = 'admin_create_user'"
                                  ).fetchone()[0] == 1
    # A second account with the same email is refused, and so is a short password.
    post(client, "/admin", {"action": "create_user", "first_name": "A", "last_name": "B",
                            "email": "new.member@example.com", "password": "another-123"})
    post(client, "/admin", {"action": "create_user", "first_name": "A", "last_name": "B",
                            "email": "short@example.com", "password": "123"})
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        assert connection.execute("SELECT COUNT(*) FROM users WHERE email IN "
                                  "('new.member@example.com', 'short@example.com')").fetchone()[0] == 1


def test_admin_can_edit_a_lot_title_and_category(client):
    lot_id = add_lot("Misleading title", 10)
    login(client, "admin@example.com", "admin")
    post(client, "/admin", {"action": "update_lot", "lot_id": str(lot_id), "title": "Desk lamp",
                            "category": "home"})
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        assert connection.execute("SELECT title, category FROM lots WHERE id = ?", (lot_id,)).fetchone() == (
            "Desk lamp", "home")
    # An unknown category or an empty title changes nothing.
    post(client, "/admin", {"action": "update_lot", "lot_id": str(lot_id), "title": "X", "category": "cars"})
    post(client, "/admin", {"action": "update_lot", "lot_id": str(lot_id), "title": " ", "category": "home"})
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        assert connection.execute("SELECT title, category FROM lots WHERE id = ?", (lot_id,)).fetchone() == (
            "Desk lamp", "home")


def test_ordinary_members_cannot_use_the_new_admin_actions(client):
    lot_id = add_lot("Some lot", 10)
    login(client, "plain@example.com")
    assert post(client, "/admin", {"action": "create_user", "first_name": "A", "last_name": "B",
                                   "email": "x@example.com", "password": "password-123"}).status_code == 403
    assert post(client, "/admin", {"action": "update_lot", "lot_id": str(lot_id), "title": "Hacked",
                                   "category": "home"}).status_code == 403
