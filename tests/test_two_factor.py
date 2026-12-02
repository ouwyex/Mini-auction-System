"""Two-factor authentication, login throttling, server-side sessions, the security log and headers."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import re
import sqlite3
import time

import pyotp
import pytest
from werkzeug.security import generate_password_hash

import app as app_module
import auth
import twofactor
from app import app as flask_app

CODE_RE = r"<code>([A-Z0-9]{5}-[A-Z0-9]{5})</code>"


class FrozenClock:
    """TOTP time frozen in the middle of a 30-second step, so codes never expire mid-test."""

    def __init__(self):
        self.now = (int(time.time()) // 30) * 30 + 15

    def time(self):
        return self.now


@pytest.fixture(autouse=True)
def frozen_totp_clock(monkeypatch):
    clock = FrozenClock()
    monkeypatch.setattr(twofactor, "time", clock)
    return clock


@pytest.fixture
def client(tmp_path):
    database_path = tmp_path / "test-auction.db"
    flask_app.config.update(TESTING=True, SECRET_KEY="test-secret", DATABASE=str(database_path),
                            REQUIRE_ADMIN_2FA=True)
    from db import BASE_DIR
    connection = sqlite3.connect(database_path)
    connection.executescript((BASE_DIR / "schema.sql").read_text(encoding="utf-8-sig"))
    connection.close()
    with flask_app.test_client() as test_client:
        set_csrf(test_client)
        yield test_client


def set_csrf(client):
    with client.session_transaction() as sess:
        sess["csrf_token"] = "test-token"


def post(client, url, data=None, ip="127.0.0.1", **kwargs):
    set_csrf(client)  # login replaces the session, so put the test token back before every POST
    return client.post(url, data={**(data or {}), "csrf_token": "test-token"},
                       environ_base={"REMOTE_ADDR": ip}, **kwargs)


def run(sql, params=()):
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        return connection.execute(sql, params).fetchone()


def add_user(email="alice@example.com", password="password-123", role="user", first=None, last=None):
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        return connection.execute(
            "INSERT INTO users (email, password_hash, role, balance, first_name, last_name) VALUES (?, ?, ?, 100, ?, ?)",
            (email, generate_password_hash(password), role, first, last),
        ).lastrowid


def logged_in_user(client):
    with client.session_transaction() as sess:
        return sess.get("user_id")


def log_in(client, email="alice@example.com", password="password-123", ip="127.0.0.1"):
    return post(client, "/login", {"email": email, "password": password}, ip=ip)


def secret_of(email="alice@example.com"):
    stored = run("SELECT totp_secret FROM users WHERE email = ?", (email,))[0]
    with flask_app.app_context():
        return twofactor.decrypt_secret(stored)


def code_at(secret, offset_steps=0):
    totp = pyotp.TOTP(secret)
    return totp.at(twofactor.time.time() + offset_steps * totp.interval)


def wrong_code(secret):
    valid = {code_at(secret, step) for step in (-1, 0, 1)}
    return next(code for code in ("000000", "111111", "222222", "333333") if code not in valid)


def enable_2fa(client, email="alice@example.com"):
    """Log in, turn 2FA on through the real pages and log out again. Returns (secret, recovery codes)."""
    log_in(client, email)
    post(client, "/account/2fa/setup")
    secret = secret_of(email)
    page = post(client, "/account/2fa/enable", {"password": "password-123", "code": code_at(secret, -1)})
    codes = re.findall(CODE_RE, page.get_data(as_text=True))
    post(client, "/logout")
    return secret, codes


# --- Two-factor authentication -----------------------------------------------------------

def test_login_without_2fa_is_unchanged(client):
    user_id = add_user()
    response = log_in(client)
    assert response.status_code == 302 and response.headers["Location"] == "/"
    assert logged_in_user(client) == user_id


def test_setup_needs_a_valid_code_before_2fa_turns_on(client):
    add_user()
    log_in(client)
    post(client, "/account/2fa/setup")
    page = client.get("/account/security").get_data(as_text=True)
    assert "data:image/svg+xml;base64," in page and "Finish setting up" in page
    secret = secret_of()
    post(client, "/account/2fa/enable", {"password": "password-123", "code": wrong_code(secret)})
    assert run("SELECT totp_enabled FROM users")[0] == 0
    response = post(client, "/account/2fa/enable", {"password": "password-123", "code": code_at(secret)})
    assert run("SELECT totp_enabled FROM users")[0] == 1
    codes = re.findall(CODE_RE, response.get_data(as_text=True))
    assert len(codes) == twofactor.RECOVERY_CODE_COUNT
    assert response.headers["Cache-Control"] == "no-store"
    # Only hashes are stored, never the plain recovery codes.
    assert run("SELECT COUNT(*) FROM recovery_codes WHERE code_hash = ?", (codes[0],))[0] == 0


def test_turning_on_2fa_needs_the_password_and_notifies_the_user(client):
    """A stolen session alone must not be enough to bind 2FA to the attacker's phone."""
    add_user()
    log_in(client)
    post(client, "/account/2fa/setup")
    secret = secret_of()
    post(client, "/account/2fa/enable", {"password": "wrong-password", "code": code_at(secret)})
    post(client, "/account/2fa/enable", {"code": code_at(secret, 1)})
    assert run("SELECT totp_enabled FROM users")[0] == 0
    post(client, "/account/2fa/enable", {"password": "password-123", "code": code_at(secret, 1)})
    assert run("SELECT totp_enabled FROM users")[0] == 1
    assert "turned on" in run("SELECT message FROM notifications")[0]


def test_totp_secret_is_encrypted_in_the_database(client):
    add_user()
    log_in(client)
    post(client, "/account/2fa/setup")
    stored = run("SELECT totp_secret FROM users")[0]
    secret = secret_of()
    assert len(secret) == 32 and secret not in stored
    # With a different key the stored value is useless.
    with flask_app.app_context():
        real_key = flask_app.config["TOTP_ENCRYPTION_KEY"]
        flask_app.config["TOTP_ENCRYPTION_KEY"] = app_module.Fernet.generate_key().decode()
        try:
            assert twofactor.decrypt_secret(stored) is None
        finally:
            flask_app.config["TOTP_ENCRYPTION_KEY"] = real_key


def test_password_alone_does_not_log_in_when_2fa_is_on(client):
    user_id = add_user()
    secret, _ = enable_2fa(client)
    response = log_in(client)
    assert response.headers["Location"] == "/login/2fa"
    assert logged_in_user(client) is None
    assert client.get("/wallet").status_code == 302  # protected pages still send you to log in
    response = post(client, "/login/2fa", {"code": code_at(secret)})
    assert response.headers["Location"] == "/" and logged_in_user(client) == user_id


def test_wrong_and_replayed_codes_are_rejected(client):
    add_user()
    secret, _ = enable_2fa(client)
    log_in(client)
    assert b"not valid" in post(client, "/login/2fa", {"code": wrong_code(secret)}, follow_redirects=True).data
    assert logged_in_user(client) is None
    code = code_at(secret, 1)
    post(client, "/login/2fa", {"code": code})
    assert logged_in_user(client) is not None
    post(client, "/logout")
    log_in(client)
    post(client, "/login/2fa", {"code": code})  # the same code a second time
    assert logged_in_user(client) is None


def test_each_recovery_code_works_only_once(client):
    add_user()
    _, codes = enable_2fa(client)
    log_in(client)
    post(client, "/login/2fa", {"code": codes[0].lower().replace("-", " ")})  # forgiving input format
    assert logged_in_user(client) is not None
    post(client, "/logout")
    log_in(client)
    post(client, "/login/2fa", {"code": codes[0]})
    assert logged_in_user(client) is None


def test_pending_2fa_login_expires(client):
    add_user()
    secret, _ = enable_2fa(client)
    log_in(client)
    with client.session_transaction() as sess:
        sess["pending_2fa_started"] = time.time() - twofactor.PENDING_LOGIN_SECONDS - 1
    response = post(client, "/login/2fa", {"code": code_at(secret)})
    assert response.headers["Location"] == "/login" and logged_in_user(client) is None


def test_turning_2fa_off_needs_password_and_code(client):
    add_user()
    secret, _ = enable_2fa(client)
    log_in(client)
    post(client, "/login/2fa", {"code": code_at(secret)})  # enable_2fa already used the previous step
    post(client, "/account/2fa/disable", {"password": "wrong-password", "code": code_at(secret, 1)})
    assert run("SELECT totp_enabled FROM users")[0] == 1
    post(client, "/account/2fa/disable", {"password": "password-123", "code": code_at(secret, 1)})
    assert run("SELECT totp_enabled, totp_secret FROM users") == (0, None)
    assert run("SELECT COUNT(*) FROM recovery_codes")[0] == 0


def test_new_recovery_codes_replace_the_old_ones(client):
    add_user()
    secret, old_codes = enable_2fa(client)
    log_in(client)
    post(client, "/login/2fa", {"code": code_at(secret)})
    page = post(client, "/account/2fa/recovery-codes", {"code": code_at(secret, 1)}).get_data(as_text=True)
    new_codes = re.findall(CODE_RE, page)
    assert len(new_codes) == twofactor.RECOVERY_CODE_COUNT and not set(new_codes) & set(old_codes)
    post(client, "/logout")
    log_in(client)
    post(client, "/login/2fa", {"code": old_codes[1]})
    assert logged_in_user(client) is None


# --- Throttling ---------------------------------------------------------------------------

def test_guessing_from_one_ip_locks_that_ip_but_not_the_owner(client):
    add_user()
    for _ in range(auth.PAIR_LIMIT):
        log_in(client, password="wrong-password", ip="10.0.0.66")
    response = log_in(client, ip="10.0.0.66")  # even the right password is refused from that IP
    assert b"Too many failed attempts" in response.data and logged_in_user(client) is None
    # The owner on another network can still log in: an attacker cannot lock them out this cheaply.
    log_in(client, ip="10.0.0.7")
    assert logged_in_user(client) is not None


def test_lock_message_is_the_same_for_unknown_emails(client):
    add_user()
    for email in ("alice@example.com", "nobody@example.com"):
        for _ in range(auth.PAIR_LIMIT):
            log_in(client, email=email, password="wrong-password")
    known = log_in(client, email="alice@example.com", password="x").get_data(as_text=True)
    unknown = log_in(client, email="nobody@example.com", password="x").get_data(as_text=True)
    # Identical pages apart from the email the form echoes back (and the per-request script nonce).
    assert "Too many failed attempts" in known
    same = lambda page, email: re.sub(r'nonce="[^"]*"', "", page.replace(email, "X"))
    assert same(known, "alice@example.com") == same(unknown, "nobody@example.com")


def test_many_failures_from_one_ip_get_http_429(client):
    for number in range(auth.IP_LIMIT):
        log_in(client, email=f"guess{number}@example.com", password="x", ip="10.0.0.99")
    assert log_in(client, email="another@example.com", password="x", ip="10.0.0.99").status_code == 429
    assert log_in(client, email="another@example.com", password="x", ip="10.0.0.5").status_code == 200


def test_lock_ends_after_the_window_and_success_clears_failures(client):
    add_user()
    for _ in range(auth.PAIR_LIMIT):
        log_in(client, password="wrong-password")
    old = (datetime.now(timezone.utc) - auth.WINDOW - timedelta(seconds=1)).isoformat()
    run("UPDATE login_failures SET created_at = ?", (old,))
    log_in(client)
    assert logged_in_user(client) is not None
    assert run("SELECT COUNT(*) FROM login_failures WHERE email = 'alice@example.com' AND created_at > ?",
               (old,))[0] == 0


def test_known_device_is_not_locked_out_by_a_distributed_attack(client):
    add_user()
    log_in(client)  # a real login marks this browser as a known device for alice
    post(client, "/logout")
    stamp = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        connection.executemany("INSERT INTO login_failures (email, ip, created_at) VALUES ('alice@example.com', ?, ?)",
                               [(f"203.0.113.{n}", stamp) for n in range(auth.ACCOUNT_LIMIT)])
    with nullcontext(flask_app.test_client()) as stranger:  # a second browser
        assert b"Too many failed attempts" in log_in(stranger, ip="198.51.100.1").data
    log_in(client, ip="198.51.100.2")  # the owner's browser still gets in
    assert logged_in_user(client) is not None


def add_failures(count, known_device=0, email="alice@example.com", kind="password"):
    stamp = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        connection.executemany(
            "INSERT INTO login_failures (email, ip, known_device, kind, created_at) VALUES (?, ?, ?, ?, ?)",
            [(email, f"203.0.113.{n % 250}", known_device, kind, stamp) for n in range(count)])


def test_log_out_other_sessions_cancels_known_device_cookies(client):
    add_user()
    log_in(client)  # this browser becomes a known device...
    post(client, "/account/sessions/revoke-others")  # ...until the account's protection changes
    post(client, "/logout")
    add_failures(auth.ACCOUNT_LIMIT)
    assert b"Too many failed attempts" in log_in(client, ip="198.51.100.2").data


def test_password_failures_do_not_use_up_the_owners_2fa_allowance(client):
    add_user()
    secret, _ = enable_2fa(client)
    log_in(client)
    post(client, "/login/2fa", {"code": code_at(secret)})  # full login: a fresh known-device cookie
    post(client, "/logout")
    add_failures(auth.ACCOUNT_LIMIT)  # an attacker's wrong passwords from many IPs
    assert log_in(client, ip="198.51.100.2").headers["Location"] == "/login/2fa"
    post(client, "/login/2fa", {"code": code_at(secret, 1)}, ip="198.51.100.2")
    assert logged_in_user(client) is not None


def test_known_device_cookie_does_not_relax_the_second_factor(client):
    add_user()
    secret, _ = enable_2fa(client)
    log_in(client)
    post(client, "/login/2fa", {"code": code_at(secret)})
    post(client, "/logout")
    add_failures(auth.SECOND_FACTOR_ACCOUNT_LIMIT, kind="second_factor")  # someone who knows the password
    assert log_in(client, ip="198.51.100.2").headers["Location"] == "/login/2fa"
    response = post(client, "/login/2fa", {"code": code_at(secret, 1)}, ip="198.51.100.2", follow_redirects=True)
    assert logged_in_user(client) is None and b"Too many failed attempts" in response.data


def test_security_page_password_checks_use_the_password_limit(client):
    """A stolen session must not give extra password guesses on top of the login page's limit."""
    add_user()
    log_in(client)
    post(client, "/account/2fa/setup")
    post(client, "/account/2fa/enable", {"password": "wrong-password", "code": code_at(secret_of())})
    assert run("SELECT kind FROM login_failures") == ("password",)  # counted as a password guess
    add_failures(auth.ACCOUNT_LIMIT)
    response = post(client, "/account/2fa/enable", {"password": "password-123", "code": code_at(secret_of())},
                    ip="198.51.100.2", follow_redirects=True)
    assert b"Too many failed attempts" in response.data and run("SELECT totp_enabled FROM users")[0] == 0


def test_known_devices_still_have_an_account_wide_cap(client):
    add_user()
    log_in(client)
    post(client, "/logout")
    add_failures(auth.KNOWN_DEVICE_ACCOUNT_LIMIT, known_device=1)
    assert b"Too many failed attempts" in log_in(client, ip="198.51.100.2").data


def test_forged_known_device_cookie_is_ignored(client):
    add_user()
    client.set_cookie(auth.KNOWN_DEVICE_COOKIE, "not-a-signed-value")
    stamp = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        connection.executemany("INSERT INTO login_failures (email, ip, created_at) VALUES ('alice@example.com', ?, ?)",
                               [(f"203.0.113.{n}", stamp) for n in range(auth.ACCOUNT_LIMIT)])
    assert b"Too many failed attempts" in log_in(client).data


def test_wrong_2fa_codes_count_towards_the_limit(client):
    add_user()
    secret, _ = enable_2fa(client)
    log_in(client)
    for _ in range(auth.PAIR_LIMIT):
        post(client, "/login/2fa", {"code": wrong_code(secret)})
    log_in(client)  # the password is still right, so this reaches the code step again...
    response = post(client, "/login/2fa", {"code": code_at(secret)}, follow_redirects=True)
    assert logged_in_user(client) is None and b"Too many failed attempts" in response.data  # ...but is locked


# --- Server-side sessions -----------------------------------------------------------------

def test_a_copied_cookie_stops_working_after_logout(client):
    add_user()
    log_in(client)
    stolen = client.get_cookie("session").value
    post(client, "/logout")
    with flask_app.test_client() as attacker:
        attacker.set_cookie("session", stolen)
        response = attacker.get("/wallet")
        assert response.status_code == 302 and "/login" in response.headers["Location"]


def test_log_out_other_sessions_and_idle_timeout(client):
    add_user()
    log_in(client)
    with nullcontext(flask_app.test_client()) as laptop:  # a second browser
        log_in(laptop)
        assert laptop.get("/wallet").status_code == 200
        page = client.get("/account/security").get_data(as_text=True)
        assert page.count("signed in") == 2 and "This device" in page
        post(client, "/account/sessions/revoke-others")
        assert laptop.get("/wallet").status_code == 302
    assert client.get("/wallet").status_code == 200
    stale = (datetime.now(timezone.utc) - auth.SESSION_IDLE_TIMEOUT - timedelta(minutes=1)).isoformat()
    run("UPDATE user_sessions SET last_seen = ?", (stale,))
    assert client.get("/wallet").status_code == 302


def test_turning_on_2fa_logs_out_other_sessions(client):
    add_user()
    with nullcontext(flask_app.test_client()) as other:  # a second browser
        log_in(other)
        enable_2fa(client)
        assert other.get("/wallet").status_code == 302


# --- Admins -------------------------------------------------------------------------------

def test_admin_page_needs_2fa(client):
    add_user("admin@example.com", role="admin")
    log_in(client, "admin@example.com")
    response = client.get("/admin")
    assert response.status_code == 302 and response.headers["Location"] == "/account/security"
    post(client, "/account/2fa/setup")
    post(client, "/account/2fa/enable", {"password": "password-123", "code": code_at(secret_of("admin@example.com"))})
    assert client.get("/admin").status_code == 200


def test_admin_block_ends_sessions_and_reset_2fa(client):
    user_id = add_user()
    enable_2fa(client)
    admin_id = add_user("admin@example.com", role="admin")
    flask_app.config["REQUIRE_ADMIN_2FA"] = False
    with nullcontext(flask_app.test_client()) as admin:  # a second browser
        log_in(admin, "admin@example.com")
        post(admin, "/admin", {"action": "reset_2fa", "user_id": str(user_id)})
        assert run("SELECT totp_enabled, totp_secret FROM users WHERE id = ?", (user_id,)) == (0, None)
        assert run("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND message LIKE 'An administrator%'",
                   (user_id,))[0] == 1
        log_in(client)  # the password alone works again
        assert logged_in_user(client) == user_id
        post(admin, "/admin", {"action": "block", "user_id": str(user_id)})
        assert run("SELECT COUNT(*) FROM user_sessions WHERE user_id = ? AND revoked_at IS NULL", (user_id,))[0] == 0
        log_page = admin.get("/admin").get_data(as_text=True)
        assert "Admin: 2FA reset" in log_page and "Admin: user blocked" in log_page
    assert run("SELECT COUNT(*) FROM security_events WHERE user_id = ? AND event = 'admin_block_user'",
               (admin_id,))[0] == 1


# --- Security log, privacy and headers ----------------------------------------------------

def test_security_log_records_logins_and_failures(client):
    user_id = add_user()
    log_in(client, password="wrong-password")
    log_in(client)
    events = [row[0] for row in sqlite3.connect(flask_app.config["DATABASE"]).execute(
        "SELECT event FROM security_events WHERE email = 'alice@example.com' OR user_id = ? ORDER BY id", (user_id,))]
    assert events == ["login_failed", "login_success"]
    page = client.get("/account/security").get_data(as_text=True)
    assert "Failed log-in" in page and "Logged in" in page


def test_security_log_cannot_be_forged_and_hides_unknown_input(client):
    log_in(client, email="evil@example.com\nlogin_success user_id=1", password="x")
    log_in(client, email="MyS3cretPassw0rd", password="x")  # a password typed into the email box
    stored = [row[0] for row in sqlite3.connect(flask_app.config["DATABASE"]).execute(
        "SELECT email FROM security_events ORDER BY id")]
    assert all("\n" not in value for value in stored)
    assert not any("MyS3cretPassw0rd" in value or "evil@example.com" in value for value in stored)
    assert all(value.startswith("unknown ") for value in stored)


def test_bid_history_shows_names_not_emails(client):
    seller = add_user("seller@example.com", first="Sam", last="Seller")
    bidder = add_user("bob@example.com", first="Bob", last="Brown")
    closes = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        lot = connection.execute(
            "INSERT INTO lots (seller_id, title, description, start_price, bid_step, current_price, closes_at) "
            "VALUES (?, 'Lamp', 'A lamp', 10, 1, 12, ?)", (seller, closes)).lastrowid
        connection.execute("INSERT INTO bids (lot_id, bidder_id, amount) VALUES (?, ?, 12)", (lot, bidder))
    page = client.get(f"/lots/{lot}").get_data(as_text=True)
    assert "Bob B." in page and "Sam S." in page
    assert "bob@example.com" not in page and "seller@example.com" not in page


def test_admin_without_2fa_sees_no_full_emails(client):
    seller = add_user("seller@example.com")
    closes = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        lot = connection.execute(
            "INSERT INTO lots (seller_id, title, description, start_price, bid_step, current_price, closes_at) "
            "VALUES (?, 'Lamp', 'A lamp', 10, 1, 10, ?)", (seller, closes)).lastrowid
    add_user("admin@example.com", role="admin")
    log_in(client, "admin@example.com")
    assert b"seller@example.com" not in client.get(f"/lots/{lot}").data
    post(client, "/account/2fa/setup")
    post(client, "/account/2fa/enable", {"password": "password-123", "code": code_at(secret_of("admin@example.com"))})
    assert b"seller@example.com" in client.get(f"/lots/{lot}").data


def test_reset_link_ignores_the_host_header(client, monkeypatch):
    """Password reset poisoning: a forged Host or X-Forwarded-Host must never end up in the e-mail."""
    import mailer
    add_user()

    def attack():
        # The attacker uses their own browser session on a forged host name, like a real attack would.
        evil = {"base_url": "http://evil.example", "headers": {"X-Forwarded-Host": "evil.example"}}
        form = client.get("/forgot-password", **evil).get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', form).group(1)
        client.post("/forgot-password", data={"email": "alice@example.com", "csrf_token": token}, **evil)

    mailer.outbox.clear()
    flask_app.config["SITE_URL"] = "https://auction.example"
    try:
        attack()
    finally:
        flask_app.config["SITE_URL"] = ""
    body = mailer.outbox[-1]["body"]
    assert "https://auction.example/reset-password/" in body and "evil.example" not in body
    # Without SITE_URL a foreign host gets no link at all (only a local development host does).
    mailer.outbox.clear()
    attack()
    assert mailer.outbox == []


def test_reset_emails_are_limited_per_address(client):
    import mailer
    add_user()
    mailer.outbox.clear()
    for _ in range(5):
        post(client, "/forgot-password", {"email": "alice@example.com"})
    assert len(mailer.outbox) == 3


def test_password_reset_and_change_end_other_sessions(client):
    import mailer
    add_user()
    with nullcontext(flask_app.test_client()) as other:  # a second browser
        log_in(other)
        log_in(client)
        post(client, "/profile", {"action": "password", "current_password": "password-123",
                                   "new_password": "brand-new-pass"})
        assert other.get("/wallet").status_code == 302 and client.get("/wallet").status_code == 200
        log_in(other, password="brand-new-pass")
        mailer.outbox.clear()
        post(client, "/forgot-password", {"email": "alice@example.com"})
        link = mailer.outbox[0]["body"].splitlines()[1]
        post(client, link[link.index("/reset-password/"):], {"password": "third-password"})
        assert other.get("/wallet").status_code == 302


def test_wrong_current_password_on_profile_counts_as_a_password_guess(client):
    add_user()
    log_in(client)
    post(client, "/profile", {"action": "password", "current_password": "wrong", "new_password": "longenough1"})
    assert run("SELECT kind FROM login_failures") == ("password",)


def test_inline_scripts_carry_the_csp_nonce(client):
    response = client.get("/")
    nonce = re.search(r"'nonce-([^']+)'", response.headers["Content-Security-Policy"]).group(1)
    page = response.get_data(as_text=True)
    scripts = re.findall(r"<script([^>]*)>", page)
    assert scripts and all(f'nonce="{nonce}"' in attrs or "src=" in attrs for attrs in scripts)


def test_security_headers_and_cookie_settings(client):
    response = client.get("/")
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert flask_app.config["SESSION_COOKIE_HTTPONLY"] and flask_app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_secret_key_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "from-env")
    assert app_module.load_secret_key() == "from-env"
    monkeypatch.delenv("SECRET_KEY")
    assert app_module.load_secret_key() != "change-this-development-key"
