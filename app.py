"""Flask entry point for the student mini-auction demo."""
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
import os
import secrets
import sqlite3
import math
import time

from cryptography.fernet import Fernet
from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import auth
import notifications
import swaps
import twofactor
import wallet
from db import BASE_DIR, DATABASE, ensure_schema, init_db

app = Flask(__name__)
# Databases that already went through ensure_schema in this process.
_checked_databases = set()

LOT_STATUSES = ("active", "closed", "unsold")
# FR-02: a bid placed in the last 30 seconds extends the auction by 2 minutes.
SOFT_CLOSE_WINDOW = timedelta(seconds=30)
SOFT_CLOSE_EXTENSION = timedelta(minutes=2)
SECRET_KEY_FILE = BASE_DIR / ".secret_key"
TOTP_KEY_FILE = BASE_DIR / ".totp_key"


def load_key(env_name, key_file, generate):
    """A key from the environment, else one generated once and kept in a git-ignored file."""
    from_env = os.environ.get(env_name)
    if from_env:
        return from_env
    if not key_file.exists():
        key_file.write_text(generate(), encoding="ascii")
        try:
            key_file.chmod(0o600)
        except OSError:
            pass
    return key_file.read_text(encoding="ascii").strip()


def load_secret_key():
    """The session-signing key: SECRET_KEY from the environment, else a random key kept in .secret_key.

    Flask sessions are signed cookies, so anyone who knows this key can forge a session cookie.
    It must never be in the repository.
    """
    return load_key("SECRET_KEY", SECRET_KEY_FILE, lambda: secrets.token_hex(32))


app.config["SECRET_KEY"] = load_secret_key()
# Encrypts the TOTP secrets in the database. Kept apart from the database and from SECRET_KEY,
# so rotating the session key does not break 2FA and a stolen database alone reveals no secrets.
app.config["TOTP_ENCRYPTION_KEY"] = load_key("TOTP_ENCRYPTION_KEY", TOTP_KEY_FILE,
                                             lambda: Fernet.generate_key().decode("ascii"))
# Administrators must turn on 2FA before they can use the admin page.
app.config["REQUIRE_ADMIN_2FA"] = True
app.config["DATABASE"] = str(DATABASE)
if os.environ.get("BEHIND_PROXY") == "1":
    # Behind one reverse proxy (nginx, a PaaS router) the client IP comes from X-Forwarded-For.
    # Only enable this when there really is a proxy, or anyone can fake their IP for the rate limit.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
# Cookie hardening: no JavaScript access, not sent on cross-site POSTs, HTTPS-only when deployed.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE") == "1"
# Compared with a real hash when the email is unknown, so response time does not reveal accounts.
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_hex(16))
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
    "img-src 'self' data:; script-src 'none'; object-src 'none'; base-uri 'self'; form-action 'self'; "
    "frame-ancestors 'none'"
)


def get_db():
    """Return one SQLite connection per request."""
    if "db" not in g:
        g.db = sqlite3.connect(app.config["DATABASE"], timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


def winning_bid(database, lot_id):
    """Highest bid on a lot; ties go to the earlier bid. None if there are no bids."""
    return database.execute(
        "SELECT id, bidder_id, amount FROM bids WHERE lot_id = ? ORDER BY amount DESC, id ASC LIMIT 1",
        (lot_id,),
    ).fetchone()


def close_expired_lots(database):
    """Close expired lots and settle their deposits; the highest bid wins, ties go to the earlier bid."""
    now = datetime.now(timezone.utc).isoformat()
    expired = database.execute(
        "SELECT id FROM lots WHERE status = 'active' AND closes_at <= ?", (now,)
    ).fetchall()
    if not expired:
        return
    try:
        database.execute("BEGIN IMMEDIATE")
        for row in expired:
            # Re-read inside the write lock: another request may have closed it already.
            lot = database.execute("SELECT * FROM lots WHERE id = ? AND status = 'active'", (row["id"],)).fetchone()
            if lot is None:
                continue
            top = winning_bid(database, lot["id"])
            database.execute("UPDATE lots SET status = ? WHERE id = ?",
                             ("closed" if top else "unsold", lot["id"]))
            # The winner's deposit counts toward the purchase; all other deposits go back to their owners.
            wallet.settle_lot(database, lot, top["bidder_id"] if top else None)
            # Swap offers that were never answered can no longer be accepted.
            swaps.expire_lot_offers(database, lot)
        database.commit()
    except Exception:
        database.rollback()
        raise


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            flash("Please log in to continue.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def admin_powers_allowed(user):
    """Admin rights need the admin role and, when required, 2FA. Every admin-only feature uses this check."""
    return bool(user) and user["role"] == "admin" and (not app.config["REQUIRE_ADMIN_2FA"] or user["totp_enabled"])


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        user = get_db().execute("SELECT role, totp_enabled FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if not user or user["role"] != "admin":
            abort(403, description="Administrator access is required.")
        if not admin_powers_allowed(user):
            # An admin account can block users and delete lots, so a password alone is not enough.
            flash("Administrators must turn on two-factor authentication before using the admin page.", "error")
            return redirect(url_for("account_security"))
        return view(*args, **kwargs)
    return wrapped


def user_required(view):
    """Wallet and deposit pages belong to regular users; administrators have no wallet."""
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        user = get_db().execute("SELECT role FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if not user or user["role"] != "user":
            abort(403, description="Administrators do not have a wallet.")
        return view(*args, **kwargs)
    return wrapped


def regular_user_or_403():
    """Swap offers are made by regular users; administrators do not take part."""
    user = get_db().execute("SELECT role FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    if not user or user["role"] != "user":
        abort(403, description="Administrators cannot take part in swaps.")


def owned_lot_or_403(lot_id):
    """Return the lot only to its owner; otherwise stop with a clear 403."""
    lot = get_db().execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
    if lot is None:
        abort(404)
    if lot["seller_id"] != session["user_id"]:
        abort(403, description="You can only manage your own lots.")
    if get_db().execute("SELECT 1 FROM bids WHERE lot_id = ? LIMIT 1", (lot_id,)).fetchone():
        abort(403, description="A lot with bids cannot be edited or cancelled.")
    return lot


@app.before_request
def prepare_request():
    if not Path(app.config["DATABASE"]).exists():
        init_db()
    # Upgrade databases created by earlier versions (profile columns, balance, wallet table, indexes).
    if app.config["DATABASE"] not in _checked_databases:
        ensure_schema(get_db())
        _checked_databases.add(app.config["DATABASE"])
    # Expiration is handled during requests, so no background worker is needed.
    close_expired_lots(get_db())
    if session.get("user_id"):
        # The cookie must point to a live server-side session: logged-out, timed-out or revoked
        # sessions stop working even if someone kept a copy of the cookie.
        user = get_db().execute("SELECT is_blocked FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if user is None:
            session.clear()
        elif not auth.session_is_valid(get_db(), session["user_id"], session.get("sid")):
            session.clear()
            flash("Your session has ended. Please log in again.", "error")
        elif user["is_blocked"]:
            session.clear()
            abort(403, description="This account is blocked.")
    if request.method == "POST":
        expected = session.get("csrf_token")
        supplied = request.form.get("csrf_token", "")
        if not expected or not secrets.compare_digest(expected, supplied):
            abort(400, description="The form expired or its security token is missing. Reload and try again.")


@app.context_processor
def common_context():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    user = None
    if session.get("user_id"):
        user = get_db().execute("SELECT id, email, role, balance FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    unread_notifications = 0
    if user:
        unread_notifications = notifications.unread_count(get_db(), user["id"])
    return {
        "current_user": user,
        "csrf_token": session["csrf_token"],
        "unread_notifications": unread_notifications,
    }


@app.errorhandler(403)
def forbidden(error):
    return render_template("error.html", code=403, message=error.description), 403


@app.errorhandler(429)
def too_many_requests(error):
    return render_template("error.html", code=429, message=error.description), 429


@app.after_request
def security_headers(response):
    """Browser-side protection: no framing (clickjacking), no MIME sniffing, no scripts, no referrer leaks."""
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith(("/login", "/account")):
        # Login forms, 2FA secrets and recovery codes must not stay in the browser or proxy cache.
        response.headers["Cache-Control"] = "no-store"
    if app.config["SESSION_COOKIE_SECURE"]:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def parse_price_filter(raw_value, label):
    """Return (price, error). An empty box means no limit; bad input gives an error message."""
    raw_value = (raw_value or "").strip()
    if not raw_value:
        return None, None
    try:
        price = float(raw_value)
    except ValueError:
        return None, f"{label} must be a number."
    if not math.isfinite(price) or price < 0:
        return None, f"{label} must be zero or more."
    return price, None


def like_pattern(text):
    """Turn user text into a LIKE pattern that matches it literally (no % or _ wildcards)."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@app.route("/")
def home():
    # Filter values come from the query string; defaults keep the old "active lots" page.
    status = request.args.get("status", "active").strip().lower()
    query = request.args.get("q", "").strip()[:100]
    min_price, min_error = parse_price_filter(request.args.get("min_price"), "Minimum price")
    max_price, max_error = parse_price_filter(request.args.get("max_price"), "Maximum price")
    if status != "all" and status not in LOT_STATUSES:
        flash("Unknown status filter; showing active lots.", "error")
        status = "active"
    for error in (min_error, max_error):
        if error:
            flash(f"{error} That filter was ignored.", "error")
    if min_price is not None and max_price is not None and min_price > max_price:
        flash("Minimum price is higher than maximum price. The price filter was ignored.", "error")
        min_price = max_price = None

    swaps_only = request.args.get("swaps") == "1"

    sql = ("SELECT id, title, current_price, closes_at, status, accepts_swaps, "
           "EXISTS (SELECT 1 FROM swap_offers WHERE swap_offers.lot_id = lots.id "
           "AND swap_offers.status = 'accepted') AS swapped FROM lots WHERE 1 = 1")
    params = []
    if swaps_only:
        sql += " AND accepts_swaps = 1"
    if status != "all":
        sql += " AND status = ?"
        params.append(status)
    if min_price is not None:
        sql += " AND current_price >= ?"
        params.append(min_price)
    if max_price is not None:
        sql += " AND current_price <= ?"
        params.append(max_price)
    if query:
        sql += " AND title LIKE ? ESCAPE '\\'"
        params.append(like_pattern(query))
    # Soonest-closing first for live auctions; most recently closed first otherwise.
    sql += " ORDER BY closes_at, id" if status == "active" else " ORDER BY closes_at DESC, id DESC"
    lots = get_db().execute(sql, params).fetchall()

    now = datetime.now(timezone.utc)
    lot_rows = []
    for lot in lots:
        remaining = None
        if lot["status"] == "active":
            try:
                seconds = max(0, int((datetime.fromisoformat(lot["closes_at"]) - now).total_seconds()))
                days, remainder = divmod(seconds, 86400)
                hours, remainder = divmod(remainder, 3600)
                remaining = f"{days}d {hours}h" if days else f"{hours}h {remainder // 60}m"
            except ValueError:
                remaining = "time unavailable"
        lot_rows.append({"lot": lot, "remaining": remaining})
    filters = {
        "status": status, "q": query, "swaps": swaps_only,
        "min_price": request.args.get("min_price", "").strip() if min_price is not None else "",
        "max_price": request.args.get("max_price", "").strip() if max_price is not None else "",
    }
    is_filtered = (status != "active" or bool(query) or min_price is not None or max_price is not None
                   or swaps_only)
    return render_template("home.html", lots=lot_rows, filters=filters, statuses=LOT_STATUSES,
                           is_filtered=is_filtered)


@app.route("/register", methods=("GET", "POST"))
def register():
    if request.method == "POST":
        first_name = request.form.get("first_name", "").strip()
        last_name = request.form.get("last_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not first_name or not last_name:
            flash("Enter your first and last name.", "error")
        elif len(first_name) > 100 or len(last_name) > 100:
            flash("Name fields must be 100 characters or fewer.", "error")
        elif not email or "@" not in email or len(email) > 254:
            flash("Enter a valid email address.", "error")
        elif len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
        else:
            database = get_db()
            password_hash = generate_password_hash(password)  # hashed in both cases, so timing is the same
            try:
                cursor = database.execute(
                    "INSERT INTO users (first_name, last_name, email, password_hash, role) "
                    "VALUES (?, ?, ?, ?, 'user')",
                    (first_name, last_name, email, password_hash),
                )
                auth.log_event(database, "account_created", user_id=cursor.lastrowid, email=email)
            except sqlite3.IntegrityError:
                database.rollback()
                auth.log_event(database, "register_existing_email", email=email)
            database.commit()
            # The same answer whether or not the email was already registered, so this form cannot be
            # used to find out who has an account. The real owner knows they already have one.
            flash("If this email was not registered before, your account is ready. Log in to continue.", "success")
            return redirect(url_for("login"))
    return render_template("register.html")


LOCKED_MESSAGE = "Too many failed attempts for this account. Wait 15 minutes and try again."
IP_LIMIT_MESSAGE = "Too many failed sign-in attempts from your network. Wait 15 minutes and try again."


def abort_if_ip_limited():
    if auth.ip_blocked(get_db(), auth.client_ip()):
        abort(429, description=IP_LIMIT_MESSAGE)


def start_session(user_id, method):
    """Log the user in with a brand-new cookie and server-side session (no session fixation)."""
    database = get_db()
    session.clear()
    session["user_id"] = user_id
    session["sid"] = auth.create_session(database, user_id)
    auth.log_event(database, "login_success", user_id=user_id, details=method)
    database.commit()


@app.route("/login", methods=("GET", "POST"))
def login():
    if request.method == "POST":
        abort_if_ip_limited()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        database = get_db()
        ip = auth.client_ip()
        # The attempt is counted before the password is checked; unknown emails are counted the same
        # way as real ones, so the lock message does not reveal which accounts exist.
        attempt = auth.begin_attempt(database, email, ip, auth.is_known_device(database, email))
        if attempt is None:
            auth.log_event(database, "login_throttled", email=email)
            database.commit()
            flash(LOCKED_MESSAGE, "error")
            return render_template("login.html")
        user = database.execute(
            "SELECT id, password_hash, is_blocked, totp_enabled FROM users WHERE email = ?", (email,)
        ).fetchone()
        password_ok = check_password_hash(user["password_hash"] if user else DUMMY_PASSWORD_HASH, password)
        if user and password_ok and not user["is_blocked"]:
            if user["totp_enabled"]:
                # The password is right, but the user is not logged in until the second factor is checked.
                auth.password_step_succeeded(database, attempt)
                auth.log_event(database, "login_password_ok", user_id=user["id"], email=email)
                database.commit()
                session.clear()
                session["pending_2fa_user_id"] = user["id"]
                session["pending_2fa_started"] = time.time()
                return redirect(url_for("login_two_factor"))
            auth.attempt_succeeded(database, attempt, email, ip)
            start_session(user["id"], "password")
            return auth.remember_device(database, redirect(url_for("home")), email)
        auth.log_event(database, "login_failed", user_id=user["id"] if user else None, email=email,
                       details="blocked account" if user and password_ok else None)
        database.commit()
        flash("Email or password is incorrect.", "error")
    return render_template("login.html")


@app.route("/login/2fa", methods=("GET", "POST"))
def login_two_factor():
    """Second login step: a 6-digit authenticator code or one recovery code."""
    user_id = session.get("pending_2fa_user_id")
    started = session.get("pending_2fa_started", 0)
    if not user_id or time.time() - started > twofactor.PENDING_LOGIN_SECONDS:
        session.pop("pending_2fa_user_id", None)
        session.pop("pending_2fa_started", None)
        flash("Your sign-in expired. Please log in again.", "error")
        return redirect(url_for("login"))
    if request.method == "POST":
        abort_if_ip_limited()
        database = get_db()
        ip = auth.client_ip()
        user = database.execute(
            "SELECT id, email, is_blocked, totp_enabled, totp_secret FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if user is None or user["is_blocked"] or not user["totp_enabled"]:
            session.clear()
            return redirect(url_for("login"))
        # No known-device exemption for codes; their own account-wide cap ignores password failures.
        attempt = auth.begin_attempt(database, user["email"], ip, kind=auth.SECOND_FACTOR)
        if attempt is None:
            auth.log_event(database, "2fa_throttled", user_id=user_id)
            database.commit()
            session.clear()
            flash(LOCKED_MESSAGE, "error")
            return redirect(url_for("login"))
        method = twofactor.verify_second_factor(database, user, request.form.get("code", ""))
        if method:
            auth.attempt_succeeded(database, attempt, user["email"], ip)
            if method == "recovery":
                auth.log_event(database, "recovery_code_used", user_id=user_id)
            database.commit()
            left = twofactor.recovery_codes_left(database, user_id)
            start_session(user_id, "password+" + method)
            if method == "recovery":
                flash(f"You used a recovery code; {left} left. Create new ones on the Security page if you "
                      "lost your authenticator.", "error" if left <= 3 else "success")
            return auth.remember_device(database, redirect(url_for("home")), user["email"])
        auth.log_event(database, "2fa_failed", user_id=user_id)
        database.commit()
        flash("The code is not valid. Enter the current 6-digit code or one recovery code.", "error")
    return render_template("login_2fa.html")


@app.post("/logout")
@login_required
def logout():
    database = get_db()
    # Revoke the server-side session, so a copy of this cookie no longer works anywhere.
    auth.revoke_session(database, session.get("sid"))
    auth.log_event(database, "logout", user_id=session["user_id"])
    database.commit()
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("home"))


def security_user():
    return get_db().execute(
        "SELECT id, email, role, password_hash, totp_secret, totp_enabled FROM users WHERE id = ?",
        (session["user_id"],),
    ).fetchone()


def render_security(user, recovery_codes=None):
    database = get_db()
    setup = None
    secret = twofactor.decrypt_secret(user["totp_secret"])
    if secret and not user["totp_enabled"]:
        uri = twofactor.provisioning_uri(secret, user["email"])
        setup = {"qr": twofactor.qr_code_data_uri(uri), "secret": twofactor.format_secret(secret)}
    return render_template(
        "security.html", user=user, setup=setup, recovery_codes=recovery_codes,
        codes_left=twofactor.recovery_codes_left(database, user["id"]) if user["totp_enabled"] else 0,
        sessions=auth.active_sessions(database, user["id"], session.get("sid")),
        events=auth.recent_events(database, user["id"], limit=15),
        admin_needs_2fa=user["role"] == "admin" and app.config["REQUIRE_ADMIN_2FA"] and not user["totp_enabled"],
    )


def confirm_identity_or_flash(user, require_password=False, totp_only=False):
    """For changes to the account's protection: the current code (and password) must be right.

    These checks are throttled like logins, so a stolen session cannot be used to guess the password
    or codes: a password check counts against the same password limit as the login page, and the
    code is only checked (and counted as a code attempt) once the password was right.
    """
    database = get_db()
    ip = auth.client_ip()
    if auth.ip_blocked(database, ip):
        flash(IP_LIMIT_MESSAGE, "error")
        return False
    if require_password:
        password_attempt = auth.begin_attempt(database, user["email"], ip)  # the password bucket
        if password_attempt is None:
            flash(LOCKED_MESSAGE, "error")
            return False
        if not check_password_hash(user["password_hash"], request.form.get("password", "")):
            auth.log_event(database, "security_check_failed", user_id=user["id"], details="password")
            database.commit()
            flash("The password is not correct.", "error")
            return False
        auth.password_step_succeeded(database, password_attempt)
        database.commit()
    attempt = auth.begin_attempt(database, user["email"], ip, kind=auth.SECOND_FACTOR)
    if attempt is None:
        flash(LOCKED_MESSAGE, "error")
        return False
    code = request.form.get("code", "")
    ok = (twofactor.use_totp_code(database, user["id"], user["totp_secret"], code) if totp_only
          else twofactor.verify_second_factor(database, user, code))
    if not ok:
        auth.log_event(database, "security_check_failed", user_id=user["id"], details="code")
        database.commit()
        flash("The code is not valid. Check that your phone's clock is correct and try the newest code.", "error")
        return False
    auth.attempt_succeeded(database, attempt, user["email"], ip)
    return True


@app.route("/account/security")
@login_required
def account_security():
    return render_security(security_user())


@app.post("/account/2fa/setup")
@login_required
def two_factor_setup():
    user = security_user()
    if user["totp_enabled"]:
        flash("Two-factor authentication is already on.", "error")
        return redirect(url_for("account_security"))
    twofactor.start_setup(get_db(), user["id"])
    get_db().commit()
    return redirect(url_for("account_security"))


@app.post("/account/2fa/enable")
@login_required
def two_factor_enable():
    database = get_db()
    user = security_user()
    if user["totp_enabled"] or not user["totp_secret"]:
        return redirect(url_for("account_security"))
    # The password is required too: otherwise someone with a stolen session could bind 2FA to their
    # own phone and keep the account for good.
    if not confirm_identity_or_flash(user, require_password=True, totp_only=True):
        return redirect(url_for("account_security"))
    codes = twofactor.enable(database, user["id"])
    notifications.create_notification(
        database, user["id"], "Two-factor authentication was turned on for your account. If this was not you, "
        "contact an administrator now.")
    # Anyone else who was logged in to this account is logged out once it gets better protection.
    auth.revoke_other_sessions(database, user["id"], session.get("sid"))
    auth.log_event(database, "2fa_enabled", user_id=user["id"])
    database.commit()
    flash("Two-factor authentication is on. Save your recovery codes now; they are shown only once.", "success")
    # The codes are rendered straight into this response (no redirect), so they never sit in the session.
    return render_security(security_user(), recovery_codes=codes)


@app.post("/account/2fa/recovery-codes")
@login_required
def two_factor_new_recovery_codes():
    database = get_db()
    user = security_user()
    if not user["totp_enabled"]:
        return redirect(url_for("account_security"))
    if not confirm_identity_or_flash(user, totp_only=True):
        return redirect(url_for("account_security"))
    codes = twofactor.new_recovery_codes(database, user["id"])
    auth.log_event(database, "recovery_codes_regenerated", user_id=user["id"])
    database.commit()
    flash("New recovery codes created. The old ones no longer work.", "success")
    return render_security(security_user(), recovery_codes=codes)


@app.post("/account/2fa/disable")
@login_required
def two_factor_disable():
    database = get_db()
    user = security_user()
    if not user["totp_enabled"]:
        # Cancelling an unfinished setup needs no code: the secret was never active.
        twofactor.disable(database, user["id"])
        database.commit()
        return redirect(url_for("account_security"))
    if not confirm_identity_or_flash(user, require_password=True):
        return redirect(url_for("account_security"))
    twofactor.disable(database, user["id"])
    auth.revoke_other_sessions(database, user["id"], session.get("sid"))
    notifications.create_notification(
        database, user["id"], "Two-factor authentication was turned off for your account. If this was not you, "
        "contact an administrator now.")
    auth.log_event(database, "2fa_disabled", user_id=user["id"])
    database.commit()
    flash("Two-factor authentication is off. Your other sessions were logged out.", "success")
    return redirect(url_for("account_security"))


@app.post("/account/sessions/revoke-others")
@login_required
def revoke_other_sessions():
    database = get_db()
    count = auth.revoke_other_sessions(database, session["user_id"], session.get("sid"))
    auth.log_event(database, "other_sessions_revoked", user_id=session["user_id"], details=f"{count} session(s)")
    database.commit()
    flash(f"Logged out of {count} other session{'' if count == 1 else 's'}.", "success")
    return redirect(url_for("account_security"))


def people_on_lot(database, user_ids, full_email_ids):
    """How to show each person on a lot page: "Alex S." (or a masked email) for the public, the full
    email only for the viewer and for the other side of a finished deal, who need to get in touch."""
    user_ids = [uid for uid in set(user_ids) if uid is not None]
    if not user_ids:
        return {}
    rows = database.execute(
        f"SELECT id, first_name, last_name, email FROM users WHERE id IN ({','.join('?' * len(user_ids))})",
        user_ids,
    ).fetchall()
    viewer = session.get("user_id")
    people = {}
    for row in rows:
        if row["id"] in full_email_ids:
            label = row["email"]
        elif row["first_name"] and row["last_name"]:
            label = f"{row['first_name']} {row['last_name'][:1]}."
        else:
            label = auth.mask_email(row["email"])
        people[row["id"]] = f"{label} (you)" if row["id"] == viewer else label
    return people


@app.route("/lots/<int:lot_id>")
def lot_detail(lot_id):
    database = get_db()
    lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
    if lot is None:
        return render_template("not_found.html"), 404
    bids = database.execute(
        "SELECT id, bidder_id, amount, created_at FROM bids WHERE lot_id = ? ORDER BY amount DESC, id ASC", (lot_id,)
    ).fetchall()
    swap = swaps.accepted_offer(database, lot_id)
    viewer = session.get("user_id")
    offers = my_offer = None
    if viewer:
        if lot["seller_id"] == viewer:
            offers = swaps.offers_for_lot(database, lot_id)  # only the seller sees every offer
        else:
            my_offer = swaps.latest_offer_by(database, lot_id, viewer)
    winner_id = bids[0]["bidder_id"] if lot["status"] == "closed" and bids and not swap else None
    # Full emails only where they are needed: your own, both sides of a finished sale or swap
    # (so they can arrange the hand-over), and administrators. Everyone else sees "Alex S.".
    deal_partner_id = winner_id or (swap["offerer_id"] if swap else None)
    full_email_ids = {viewer}
    if viewer and deal_partner_id and viewer in (lot["seller_id"], deal_partner_id):
        full_email_ids |= {lot["seller_id"], deal_partner_id}
    involved = [lot["seller_id"], winner_id] + [bid["bidder_id"] for bid in bids]
    involved += [offer["offerer_id"] for offer in offers or []] + ([swap["offerer_id"]] if swap else [])
    if viewer and admin_powers_allowed(
            database.execute("SELECT role, totp_enabled FROM users WHERE id = ?", (viewer,)).fetchone()):
        full_email_ids |= set(involved)  # same gate as the admin page: an admin without 2FA sees no more than anyone
    people = people_on_lot(database, involved, full_email_ids)
    deposit = None
    if viewer:
        deposit = database.execute("SELECT status, amount FROM deposits WHERE lot_id = ? AND user_id = ?",
                                  (lot_id, viewer)).fetchone()
    return render_template("lot_detail.html", lot=lot, bids=bids, winner=people.get(winner_id), deposit=deposit,
                           deposit_amount=wallet.deposit_amount(lot["start_price"]),
                           swap=swap, offers=offers, my_offer=my_offer, people=people)


def parse_closing_time(value):
    """Parse datetime-local input; this demo treats its value as UTC."""
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


@app.route("/lots/new", methods=("GET", "POST"))
@login_required
def create_lot():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        closes_at = parse_closing_time(request.form.get("closes_at"))
        accepts_swaps = 1 if request.form.get("accepts_swaps") else 0
        try:
            start_price = float(request.form.get("start_price", ""))
            bid_step = float(request.form.get("bid_step", ""))
        except (TypeError, ValueError):
            start_price = bid_step = 0
        if not title:
            flash("Title is required.", "error")
        elif not description:
            flash("Description is required.", "error")
        elif not math.isfinite(start_price) or not math.isfinite(bid_step) or start_price <= 0 or bid_step <= 0:
            flash("Start price and bid step must be valid numbers greater than zero.", "error")
        elif not closes_at:
            flash("Enter a valid closing time.", "error")
        elif closes_at <= datetime.now(timezone.utc):
            flash("Closing time must be in the future.", "error")
        else:
            get_db().execute(
                "INSERT INTO lots (seller_id, title, description, start_price, bid_step, current_price, closes_at, "
                "accepts_swaps) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session["user_id"], title, description, start_price, bid_step, start_price, closes_at.isoformat(),
                 accepts_swaps),
            )
            get_db().commit()
            flash("Lot created.", "success")
            return redirect(url_for("home"))
    return render_template("new_lot.html")


@app.route("/lots/<int:lot_id>/edit", methods=("GET", "POST"))
@login_required
def edit_lot(lot_id):
    lot = owned_lot_or_403(lot_id)
    if lot["status"] != "active":
        abort(403, description="Only active lots can be edited.")
    if get_db().execute("SELECT 1 FROM deposits WHERE lot_id = ? LIMIT 1", (lot_id,)).fetchone():
        abort(403, description="A lot with paid deposits cannot be edited.")
    if get_db().execute("SELECT 1 FROM swap_offers WHERE lot_id = ? LIMIT 1", (lot_id,)).fetchone():
        abort(403, description="A lot with swap offers cannot be edited.")
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        closing = parse_closing_time(request.form.get("closes_at"))
        accepts_swaps = 1 if request.form.get("accepts_swaps") else 0
        if not title or not description:
            flash("Title and description are required.", "error")
        elif not closing or closing <= datetime.now(timezone.utc):
            flash("Closing time must be a valid future time.", "error")
        else:
            try:
                price, step = float(request.form.get("start_price", "")), float(request.form.get("bid_step", ""))
            except (TypeError, ValueError):
                price = step = 0
            if not math.isfinite(price) or not math.isfinite(step) or price <= 0 or step <= 0:
                flash("Start price and bid step must be greater than zero.", "error")
            else:
                get_db().execute(
                    "UPDATE lots SET title = ?, description = ?, start_price = ?, bid_step = ?, "
                    "current_price = ?, closes_at = ?, accepts_swaps = ? WHERE id = ? AND seller_id = ?",
                    (title, description, price, step, price, closing.isoformat(), accepts_swaps, lot_id,
                     session["user_id"]),
                )
                get_db().commit()
                return redirect(url_for("my_lots"))
    return render_template("new_lot.html", lot=lot, editing=True)


@app.post("/lots/<int:lot_id>/cancel")
@login_required
def cancel_lot(lot_id):
    lot = owned_lot_or_403(lot_id)
    if lot["status"] != "active":
        abort(403, description="Only active lots can be cancelled.")
    database = get_db()
    try:
        database.execute("BEGIN IMMEDIATE")
        wallet.remove_lot_deposits(database, lot, "Lot cancelled")
        swaps.remove_lot_offers(database, lot, "Lot cancelled")
        database.execute("DELETE FROM lots WHERE id = ? AND seller_id = ?", (lot_id, session["user_id"]))
        database.commit()
    except sqlite3.Error:
        database.rollback()
        flash("We could not cancel the lot. Please try again.", "error")
        return redirect(url_for("my_lots"))
    flash("Lot cancelled. Any deposits were returned and swap offers were cancelled.", "success")
    return redirect(url_for("my_lots"))


@app.post("/lots/<int:lot_id>/bid")
@login_required
def place_bid(lot_id):
    raw_amount = request.form.get("amount", "")
    try:
        # Bids are whole cents so prices stay tidy.
        amount = round(float(raw_amount), 2)
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError
    except (TypeError, ValueError):
        flash("Bid amount must be a valid number greater than zero.", "error")
        return redirect(url_for("lot_detail", lot_id=lot_id))
    database = get_db()
    try:
        database.execute("BEGIN IMMEDIATE")
        lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
        if not lot:
            raise ValueError("This lot does not exist.")
        if lot["status"] != "active":
            raise ValueError("This lot is not active.")
        if lot["seller_id"] == session["user_id"]:
            raise ValueError("You cannot bid on your own lot.")
        if datetime.fromisoformat(lot["closes_at"]) <= datetime.now(timezone.utc):
            raise ValueError("Bidding has closed for this lot.")
        if not database.execute("SELECT 1 FROM deposits WHERE lot_id = ? AND user_id = ? AND status = 'held'",
                                (lot_id, session["user_id"])).fetchone():
            raise ValueError(f"Pay the {wallet.deposit_amount(lot['start_price']):.2f} deposit before bidding on this lot.")
        previous = winning_bid(database, lot_id)
        minimum = lot["current_price"] + lot["bid_step"] if previous else lot["start_price"]
        if amount < minimum:
            raise ValueError(f"Bid must be at least {minimum:.2f}.")
        # The held amount must cover the bidder's entire current maximum bid.
        # Both reserve changes and the bid are protected by BEGIN IMMEDIATE.
        wallet.reserve_bid(database, session["user_id"], lot, amount)
        if previous and previous["bidder_id"] != session["user_id"]:
            wallet.release_bid_reserve(database, lot, previous["bidder_id"])
        database.execute("INSERT INTO bids (lot_id, bidder_id, amount) VALUES (?, ?, ?)",
                         (lot_id, session["user_id"], amount))
        closes_at = datetime.fromisoformat(lot["closes_at"])
        extended = closes_at - datetime.now(timezone.utc) <= SOFT_CLOSE_WINDOW
        new_closes_at = (closes_at + SOFT_CLOSE_EXTENSION) if extended else closes_at
        database.execute("UPDATE lots SET current_price = ?, closes_at = ? WHERE id = ?",
                         (amount, new_closes_at.isoformat(), lot_id))
        notifications.notify_outbid(database, previous, session["user_id"], lot, amount)
        database.commit()
        flash("Your bid was placed. The auction was extended by 2 minutes." if extended
              else "Your bid was placed.", "success")
    except ValueError as error:
        database.rollback()
        flash(str(error), "error")
    except sqlite3.Error:
        database.rollback()
        flash("We could not place your bid. Please try again.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.route("/my-lots")
@login_required
def my_lots():
    lots = get_db().execute(
        "SELECT lots.*, "
        "(SELECT COUNT(*) FROM swap_offers WHERE swap_offers.lot_id = lots.id AND swap_offers.status = 'pending') "
        "AS pending_offers, "
        "EXISTS (SELECT 1 FROM swap_offers WHERE swap_offers.lot_id = lots.id AND swap_offers.status = 'accepted') "
        "AS swapped FROM lots WHERE seller_id = ? ORDER BY id DESC", (session["user_id"],)).fetchall()
    return render_template("my_lots.html", lots=lots)


@app.route("/my-bids")
@login_required
def my_bids():
    rows = get_db().execute(
        "SELECT lots.*, bids.amount AS my_bid, "
        "EXISTS (SELECT 1 FROM swap_offers WHERE swap_offers.lot_id = lots.id AND swap_offers.status = 'accepted') "
        "AS swapped, "
        "CASE WHEN lots.status = 'closed' AND bids.bidder_id = "
        "(SELECT bidder_id FROM bids b2 WHERE b2.lot_id = lots.id ORDER BY amount DESC, id ASC LIMIT 1) "
        "AND NOT EXISTS (SELECT 1 FROM swap_offers WHERE swap_offers.lot_id = lots.id "
        "AND swap_offers.status = 'accepted') "
        "THEN 1 ELSE 0 END AS won FROM bids JOIN lots ON lots.id = bids.lot_id "
        "WHERE bids.bidder_id = ? ORDER BY bids.id DESC", (session["user_id"],),
    ).fetchall()
    return render_template("my_bids.html", bids=rows)


@app.post("/lots/<int:lot_id>/swap-offers")
@login_required
def offer_swap(lot_id):
    """Offer one of your own items instead of money on a lot that accepts swaps."""
    regular_user_or_403()
    database = get_db()
    try:
        title, description, value = swaps.parse_offer(
            request.form.get("item_title"), request.form.get("item_description"),
            request.form.get("estimated_value"))
        database.execute("BEGIN IMMEDIATE")
        lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
        if not lot:
            raise ValueError("This lot does not exist.")
        if lot["status"] != "active" or datetime.fromisoformat(lot["closes_at"]) <= datetime.now(timezone.utc):
            raise ValueError("This lot is not active.")
        if not lot["accepts_swaps"]:
            raise ValueError("The seller does not accept item swaps for this lot.")
        if lot["seller_id"] == session["user_id"]:
            raise ValueError("You cannot offer a swap on your own lot.")
        swaps.create_offer(database, lot, session["user_id"], title, description, value)
        database.commit()
        flash("Your swap offer was sent. The seller will accept or reject it.", "success")
    except ValueError as error:
        database.rollback()
        flash(str(error), "error")
    except sqlite3.Error:
        database.rollback()
        flash("We could not send your offer. Please try again.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id))


def answer_swap(offer_id, action):
    """Accept or reject (seller) or withdraw (offerer) one pending swap offer."""
    database = get_db()
    offer = swaps.get_offer(database, offer_id)
    if offer is None:
        abort(404)
    if action == "withdraw":
        if offer["offerer_id"] != session["user_id"]:
            abort(403, description="You can only withdraw your own swap offers.")
    elif offer["seller_id"] != session["user_id"]:
        abort(403, description="Only the seller of the lot can answer swap offers.")
    lot_id = offer["lot_id"]
    try:
        database.execute("BEGIN IMMEDIATE")
        # Re-read inside the write lock: the offer or the lot may have changed a moment ago.
        offer = swaps.get_offer(database, offer_id)
        if offer is None or offer["status"] != swaps.PENDING:
            raise ValueError("This offer has already been answered, withdrawn, or has expired.")
        lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
        if action != "withdraw" and (
                lot["status"] != "active" or datetime.fromisoformat(lot["closes_at"]) <= datetime.now(timezone.utc)):
            raise ValueError("This lot is no longer active, so its offers can no longer be answered.")
        if action == "accept":
            swaps.accept_offer(database, offer, lot)
            message = "Swap accepted. The lot is closed and all deposits were returned."
        elif action == "reject":
            swaps.reject_offer(database, offer, lot)
            message = "Swap offer rejected."
        else:
            swaps.withdraw_offer(database, offer)
            message = "Your swap offer was withdrawn."
        database.commit()
        flash(message, "success")
    except ValueError as error:
        database.rollback()
        flash(str(error), "error")
    except sqlite3.Error:
        database.rollback()
        flash("We could not update the swap offer. Please try again.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.post("/swap-offers/<int:offer_id>/accept")
@login_required
def accept_swap(offer_id):
    return answer_swap(offer_id, "accept")


@app.post("/swap-offers/<int:offer_id>/reject")
@login_required
def reject_swap(offer_id):
    return answer_swap(offer_id, "reject")


@app.post("/swap-offers/<int:offer_id>/withdraw")
@login_required
def withdraw_swap(offer_id):
    return answer_swap(offer_id, "withdraw")


@app.route("/my-swaps")
@login_required
def my_swaps():
    return render_template("my_swaps.html", offers=swaps.user_offers(get_db(), session["user_id"]))


@app.route("/notifications")
@login_required
def notification_list():
    rows = notifications.get_notifications(get_db(), session["user_id"])
    return render_template("notifications.html", notifications=rows)


@app.post("/notifications/<int:notification_id>/read")
@login_required
def mark_notification_read(notification_id):
    notifications.mark_notification_read(get_db(), notification_id, session["user_id"])
    get_db().commit()
    return redirect(url_for("notification_list"))


@app.post("/notifications/read-all")
@login_required
def mark_all_notifications_read():
    notifications.mark_all_read(get_db(), session["user_id"])
    get_db().commit()
    return redirect(url_for("notification_list"))


@app.route("/wallet")
@user_required
def wallet_page():
    database = get_db()
    deposits, held_total = wallet.user_deposits(database, session["user_id"])
    return render_template(
        "wallet.html",
        balance=wallet.get_balance(database, session["user_id"]),
        held_total=held_total,
        deposits=deposits,
        transactions=wallet.history(database, session["user_id"]),
        labels=wallet.LABELS,
        max_top_up=wallet.MAX_TOP_UP,
    )


@app.post("/wallet/top-up")
@user_required
def top_up():
    try:
        amount = round(float(request.form.get("amount", "")), 2)
    except (TypeError, ValueError):
        amount = 0
    if not math.isfinite(amount) or amount <= 0 or amount > wallet.MAX_TOP_UP:
        flash(f"Enter an amount greater than zero and at most {wallet.MAX_TOP_UP:.2f}.", "error")
        return redirect(url_for("wallet_page"))
    database = get_db()
    try:
        database.execute("BEGIN IMMEDIATE")
        balance = wallet.top_up(database, session["user_id"], amount)
        database.commit()
    except sqlite3.Error:
        database.rollback()
        flash("We could not update your wallet. Please try again.", "error")
        return redirect(url_for("wallet_page"))
    flash(f"Added {amount:.2f} to your wallet. New balance: {balance:.2f}.", "success")
    return redirect(url_for("wallet_page"))


@app.post("/lots/<int:lot_id>/deposit")
@user_required
def pay_deposit(lot_id):
    database = get_db()
    try:
        database.execute("BEGIN IMMEDIATE")
        lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
        if not lot:
            raise ValueError("This lot does not exist.")
        if lot["status"] != "active" or datetime.fromisoformat(lot["closes_at"]) <= datetime.now(timezone.utc):
            raise ValueError("This lot is not active.")
        if lot["seller_id"] == session["user_id"]:
            raise ValueError("You cannot pay a deposit on your own lot.")
        amount = wallet.pay_deposit(database, session["user_id"], lot)
        database.commit()
        flash(f"Deposit of {amount:.2f} paid. You can now bid on this lot.", "success")
    except ValueError as error:
        database.rollback()
        flash(str(error), "error")
    except sqlite3.Error:
        database.rollback()
        flash("We could not take the deposit. Please try again.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.route("/admin", methods=("GET", "POST"))
@admin_required
def admin():
    database = get_db()
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action in ("block", "unblock"):
                user_id = int(request.form.get("user_id", ""))
                if user_id == session["user_id"] and action == "block":
                    abort(403, description="You cannot block your own administrator account.")
                changed = database.execute("UPDATE users SET is_blocked = ? WHERE id = ? AND role = 'user'",
                                           (1 if action == "block" else 0, user_id)).rowcount
                if changed and action == "block":
                    auth.revoke_other_sessions(database, user_id)  # end every session of the blocked user
                if changed:
                    auth.log_event(database, f"admin_{action}_user", user_id=session["user_id"],
                                   details=f"target user {user_id}")
            elif action == "reset_2fa":
                # For a user who lost both the phone and the recovery codes (after checking who they are).
                user_id = int(request.form.get("user_id", ""))
                target = database.execute("SELECT id FROM users WHERE id = ? AND role = 'user' AND totp_enabled = 1",
                                          (user_id,)).fetchone()
                if target:
                    twofactor.disable(database, user_id)
                    auth.revoke_other_sessions(database, user_id)
                    notifications.create_notification(
                        database, user_id, "An administrator turned off two-factor authentication on your account. "
                        "Turn it on again on the Security page.")
                    auth.log_event(database, "admin_reset_2fa", user_id=session["user_id"],
                                   details=f"target user {user_id}")
            elif action == "delete_lot":
                lot_id = int(request.form.get("lot_id", ""))
                lot = database.execute("SELECT id, title FROM lots WHERE id = ?", (lot_id,)).fetchone()
                if lot:
                    # Refund held deposits and clear deposit rows so the lot can be removed.
                    wallet.remove_lot_deposits(database, lot, "Lot removed")
                    swaps.remove_lot_offers(database, lot, "Lot removed")
                    auth.log_event(database, "admin_delete_lot", user_id=session["user_id"],
                                   details=f"lot {lot_id} '{lot['title']}'")
                database.execute("DELETE FROM bids WHERE lot_id = ?", (lot_id,))
                database.execute("DELETE FROM lots WHERE id = ?", (lot_id,))
            else:
                abort(400, description="Unknown admin action.")
        except ValueError:
            abort(400, description="Invalid item ID.")
        database.commit()
        flash("Admin action completed.", "success")
        return redirect(url_for("admin"))
    users = database.execute(
        "SELECT id, email, is_blocked, totp_enabled FROM users WHERE role = 'user' ORDER BY id").fetchall()
    lots = database.execute("SELECT id, title, status FROM lots ORDER BY id").fetchall()
    events = database.execute(
        "SELECT security_events.*, users.email AS user_email FROM security_events "
        "LEFT JOIN users ON users.id = security_events.user_id ORDER BY security_events.id DESC LIMIT 50").fetchall()
    return render_template("admin.html", users=users, lots=lots, events=events)


if __name__ == "__main__":
    init_db()
    # The Werkzeug debugger runs arbitrary Python from the browser, so it is opt-in (FLASK_DEBUG=1), never default.
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
