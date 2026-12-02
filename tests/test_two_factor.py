"""Two-factor authentication, login lockout and security headers."""
from datetime import datetime, timedelta, timezone
import re
import sqlite3
import time

import pyotp
import pytest
from werkzeug.security import generate_password_hash

import app as app_module
import twofactor
from app import app as flask_app


@pytest.fixture
def client(tmp_path):
    database_path = tmp_path / "test-auction.db"
    flask_app.config.update(TESTING=True, SECRET_KEY="test-secret", DATABASE=str(database_path))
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


def post(client, url, data=None, **kwargs):
    set_csrf(client)  # login clears the session, so put the test token back before every POST
    return client.post(url, data={**(data or {}), "csrf_token": "test-token"}, **kwargs)


def run(sql, params=()):
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        return connection.execute(sql, params).fetchone()


def add_user(email="alice@example.com", password="password-123"):
    with sqlite3.connect(flask_app.config["DATABASE"]) as connection:
        return connection.execute(
            "INSERT INTO users (email, password_hash, role, balance) VALUES (?, ?, 'user', 100)",
            (email, generate_password_hash(password)),
        ).lastrowid


def logged_in_user(client):
    with client.session_transaction() as sess:
        return sess.get("user_id")


def log_in(client, email="alice@example.com", password="password-123"):
    return post(client, "/login", {"email": email, "password": password})


def code_at(secret, offset_steps=0):
    totp = pyotp.TOTP(secret)
    return totp.at(time.time() + offset_steps * totp.interval)


def enable_2fa(client, email="alice@example.com"):
    """Log in, turn 2FA on through the real pages and log out again. Returns (secret, recovery codes)."""
    log_in(client, email)
    post(client, "/account/2fa/setup")
    secret = run("SELECT totp_secret FROM users WHERE email = ?", (email,))[0]
    page = post(client, "/account/2fa/enable", {"code": code_at(secret, -1)})
    codes = re.findall(r"<code>([A-Z0-9]{5}-[A-Z0-9]{5})</code>", page.get_data(as_text=True))
    post(client, "/logout")
    return secret, codes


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
    secret = run("SELECT totp_secret FROM users")[0]
    post(client, "/account/2fa/enable", {"code": "000000" if code_at(secret) != "000000" else "111111"})
    assert run("SELECT totp_enabled FROM users")[0] == 0
    response = post(client, "/account/2fa/enable", {"code": code_at(secret)})
    assert run("SELECT totp_enabled FROM users")[0] == 1
    codes = re.findall(r"<code>([A-Z0-9]{5}-[A-Z0-9]{5})</code>", response.get_data(as_text=True))
    assert len(codes) == twofactor.RECOVERY_CODE_COUNT
    assert response.headers["Cache-Control"] == "no-store"
    # Only hashes are stored, never the plain recovery codes.
    assert run("SELECT COUNT(*) FROM recovery_codes WHERE code_hash = ?", (codes[0],))[0] == 0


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
    wrong = "123456" if code_at(secret) != "123456" else "654321"
    assert b"not valid" in post(client, "/login/2fa", {"code": wrong}, follow_redirects=True).data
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


def test_account_locks_after_five_failures_even_for_the_right_password(client):
    add_user()
    for _ in range(twofactor.MAX_FAILED_ATTEMPTS):
        log_in(client, password="wrong-password")
    response = log_in(client)
    assert b"locked" in response.data and logged_in_user(client) is None
    # When the lockout is over, the right password works again and the counter is reset.
    run("UPDATE users SET locked_until = ?", ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
    log_in(client)
    assert logged_in_user(client) is not None
    assert run("SELECT failed_logins, locked_until FROM users") == (0, None)


def test_wrong_2fa_codes_also_count_towards_the_lockout(client):
    add_user()
    secret, _ = enable_2fa(client)
    log_in(client)
    wrong = "000000" if code_at(secret) != "000000" else "111111"
    for _ in range(twofactor.MAX_FAILED_ATTEMPTS):
        post(client, "/login/2fa", {"code": wrong})
    assert run("SELECT locked_until FROM users")[0] is not None
    log_in(client)
    response = post(client, "/login/2fa", {"code": code_at(secret)}, follow_redirects=True)
    assert logged_in_user(client) is None and b"locked" in response.data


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
    new_codes = re.findall(r"<code>([A-Z0-9]{5}-[A-Z0-9]{5})</code>", page)
    assert len(new_codes) == twofactor.RECOVERY_CODE_COUNT and not set(new_codes) & set(old_codes)
    post(client, "/logout")
    log_in(client)
    post(client, "/login/2fa", {"code": old_codes[1]})
    assert logged_in_user(client) is None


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
