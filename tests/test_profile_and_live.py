"""Profile page, live lot snapshot and the redesigned shell."""
from test_deposits import add_lot, add_user, client, db, login_as, post  # noqa: F401  (client is a fixture)


def test_profile_requires_login(client):
    assert client.get("/profile").status_code == 302


def test_profile_shows_activity_and_wallet(client):
    seller, buyer = add_user("seller@example.com"), add_user("buyer@example.com", balance=500)
    lot = add_lot(seller, start_price=100, title="Antique clock")
    login_as(client, buyer)
    post(client, f"/lots/{lot}/deposit")
    post(client, f"/lots/{lot}/bid", {"amount": "100"})
    page = client.get("/profile").get_data(as_text=True)
    assert "buyer@example.com" in page and "Antique clock" in page and "Leading" in page
    assert "Bids placed" in page and "400\u00a0₸" in page and "100\u00a0₸" in page   # available and held
    login_as(client, seller)
    page = client.get("/profile").get_data(as_text=True)
    assert "Antique clock" in page and "Lots listed" in page


def test_profile_updates_name_and_password(client):
    user = add_user("me@example.com")
    login_as(client, user)
    page = post(client, "/profile", {"action": "name", "first_name": "Dana", "last_name": "Sultan"},
                follow_redirects=True).get_data(as_text=True)
    assert "Profile updated" in page and "Dana Sultan" in page and ">DS<" in page
    assert b"Enter your first and last name" in post(client, "/profile", {"action": "name", "first_name": "",
                                                                        "last_name": "x"}, follow_redirects=True).data
    assert b"not correct" in post(client, "/profile", {"action": "password", "current_password": "wrong",
                                                       "new_password": "longenough1"}, follow_redirects=True).data
    assert post(client, "/profile", {"action": "nope"}).status_code == 400


def test_admin_profile_has_no_wallet(client):
    admin = add_user("admin@example.com", role="admin")
    login_as(client, admin)
    page = client.get("/profile").get_data(as_text=True)
    assert "Administrator" in page and "Held in deposits" not in page


def test_live_snapshot_reports_price_and_minimum(client):
    seller, buyer = add_user("seller@example.com"), add_user("buyer@example.com", balance=500)
    lot = add_lot(seller, start_price=100)
    assert client.get(f"/lots/{lot}/live").get_json()["minimum_bid"] == 100
    login_as(client, buyer)
    post(client, f"/lots/{lot}/deposit")
    post(client, f"/lots/{lot}/bid", {"amount": "120"})
    data = client.get(f"/lots/{lot}/live").get_json()
    assert data["current_price"] == 120 and data["bid_count"] == 1 and data["status"] == "active"
    assert data["minimum_bid"] > 120
    assert client.get("/lots/9999/live").status_code == 404


def test_shell_has_theme_toggle_and_formatted_dates(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller)
    page = client.get(f"/lots/{lot}").get_data(as_text=True)
    assert "data-theme-toggle" in page and "UTC" in page and "+00:00</" not in page
