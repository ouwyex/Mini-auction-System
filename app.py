"""Flask entry point for the student mini-auction demo."""
from currency import money
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
import secrets
import sqlite3
import math
import os
import time

from cryptography.fernet import Fernet
from markupsafe import Markup
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request, send_from_directory,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from auction_categories import classify_auction
import auth
import bidding
import hashlib
import i18n
import mailer
import media
import notifications
import social
import swaps
import twofactor
import wallet
from db import BASE_DIR, DATABASE, ensure_schema, init_db

app = Flask(__name__)
# Databases that already went through ensure_schema in this process.
_checked_databases = set()

LOT_STATUSES = ("active", "closed", "unsold")
SOFT_CLOSE_WINDOW = bidding.SOFT_CLOSE_WINDOW
SOFT_CLOSE_EXTENSION = bidding.SOFT_CLOSE_EXTENSION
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
    It must never be in the repository, and there is no fixed fallback value.
    """
    return load_key("SECRET_KEY", SECRET_KEY_FILE, lambda: secrets.token_hex(32))


app.config["SECRET_KEY"] = load_secret_key()
# Encrypts the TOTP secrets in the database. Kept apart from the database and from SECRET_KEY,
# so rotating the session key does not break 2FA and a stolen database alone reveals no secrets.
app.config["TOTP_ENCRYPTION_KEY"] = load_key("TOTP_ENCRYPTION_KEY", TOTP_KEY_FILE,
                                             lambda: Fernet.generate_key().decode("ascii"))
# Administrators must turn on 2FA before they can use the admin page.
app.config["REQUIRE_ADMIN_2FA"] = True
# Cookie hardening: no JavaScript access, not sent on cross-site POSTs, HTTPS-only when deployed.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE") == "1"
# Links in e-mails (password reset) are built from this address, never from the request's Host
# header, which a visitor controls. Example: https://USERNAME.pythonanywhere.com
app.config["SITE_URL"] = (os.environ.get("SITE_URL") or "").rstrip("/")
if os.environ.get("TRUSTED_HOSTS"):
    # Requests for any other host name are refused (comma-separated, e.g. "user.pythonanywhere.com").
    app.config["TRUSTED_HOSTS"] = [host.strip() for host in os.environ["TRUSTED_HOSTS"].split(",") if host.strip()]
# On a host such as PythonAnywhere the site runs behind an HTTPS proxy. BEHIND_PROXY=1 takes the client
# IP (for rate limits) and the https scheme from the proxy, and keeps the session cookie on HTTPS only.
# X-Forwarded-Host is not trusted: links in e-mails use SITE_URL instead.
if os.environ.get("BEHIND_PROXY") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    app.config["SESSION_COOKIE_SECURE"] = True
# Compared with a real hash when the email is unknown, so response time does not reveal accounts.
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_hex(16))
app.config["DATABASE"] = str(DATABASE)
app.config["UPLOAD_FOLDER"] = str(media.UPLOAD_DIR)
# Slightly above the photo limit so the form fields still fit; media.read_photo enforces 3 MB.
app.config["MAX_CONTENT_LENGTH"] = media.MAX_PHOTO_BYTES + 512 * 1024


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


winning_bid = bidding.winning_bid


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
            # Highest bid wins if it meets the reserve price; deposits are settled and the seller is paid.
            bidding.close_lot(database, lot)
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
            abort(403, description="This page is for members who buy and sell. Administrators do not have a wallet.")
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
def choose_language():
    """The language picked with the switcher, otherwise the browser's preferred one."""
    chosen = session.get("lang")
    g.lang = chosen if chosen in i18n.LANGUAGES else i18n.best_match(request.accept_languages)


@app.route("/lang/<code>")
def set_language(code):
    if code in i18n.LANGUAGES:
        session["lang"] = code
    target = request.args.get("next", "")
    return redirect(target if target.startswith("/") and not target.startswith("//") else url_for("home"))


def _(text, **values):
    """Translate a fixed interface text. Translations are trusted; inserted values are HTML-escaped."""
    translated = i18n.gettext(getattr(g, "lang", i18n.DEFAULT), text)
    return Markup(translated).format(**values) if values else Markup(translated)


def plural(count, one, many, **values):
    """English singular or plural form, translated as a whole sentence: plural(3, "{n} bid", "{n} bids")."""
    return _(one if count == 1 else many, n=count, **values)


app.jinja_env.globals.update(_=_, plural=plural, languages=i18n.LANGUAGES)
# Labels that live in Python (categories, conditions) are translated when shown.
app.jinja_env.globals.update(category_label=lambda code: _(media.category_label(code)),
                             condition_label=lambda code: _(media.condition_label(code)))
app.jinja_env.filters["tr"] = lambda text: i18n.translate_message(getattr(g, "lang", i18n.DEFAULT), text)


@app.before_request
def prepare_request():
    if not Path(app.config["DATABASE"]).exists():
        init_db()
    # Upgrade databases created by earlier versions (profile columns, balance, wallet table, indexes).
    if app.config["DATABASE"] not in _checked_databases:
        ensure_schema(get_db())
        _checked_databases.add(app.config["DATABASE"])
    # Expiration and "ending soon" reminders are handled during requests, so no background worker is needed.
    close_expired_lots(get_db())
    send_ending_soon_reminders(get_db())
    if session.get("user_id"):
        user = get_db().execute("SELECT is_blocked FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if user is None:
            session.clear()
        elif not auth.session_is_valid(get_db(), session["user_id"], session.get("sid")):
            # The cookie must point to a live server-side session: logged-out, timed-out or revoked
            # sessions stop working even if someone kept a copy of the cookie.
            lang = session.get("lang")
            session.clear()
            if lang:
                session["lang"] = lang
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
        user = get_db().execute("SELECT id, email, role, balance, first_name, last_name FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    unread_notifications = 0
    if user:
        unread_notifications = notifications.unread_count(get_db(), user["id"])
    return {
        "current_user": user,
        "csrf_token": session["csrf_token"],
        "unread_notifications": unread_notifications,
        "csp_nonce": csp_nonce(),
    }


def csp_nonce():
    """A fresh random value per response: only <script nonce="..."> tags with it may run inline."""
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(16)
    return g.csp_nonce


@app.after_request
def security_headers(response):
    """Browser-side protection: no framing (clickjacking), no MIME sniffing, no foreign or injected scripts."""
    response.headers.setdefault("Content-Security-Policy", (
        f"default-src 'self'; script-src 'self' 'nonce-{csp_nonce()}'; "
        "style-src 'self' https://fonts.googleapis.com; style-src-attr 'unsafe-inline'; "
        "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"))
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith(("/login", "/account", "/profile", "/forgot-password", "/reset-password")):
        # Login forms, reset links, 2FA secrets and recovery codes must not stay in any cache.
        response.headers["Cache-Control"] = "no-store"
    if app.config["SESSION_COOKIE_SECURE"]:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def format_datetime(value, with_time=True):
    """'1 Dec 2026, 14:05 UTC' from an ISO or SQLite timestamp; unknown values are shown as they are."""
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(str(value).replace(" ", "T"))
    except ValueError:
        return value
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    month = i18n.gettext(getattr(g, "lang", i18n.DEFAULT), f"{moment:%b}")
    text = f"{moment.day} {month} {moment:%Y}"
    return f"{text}, {moment:%H:%M} UTC" if with_time else text


def initials(first_name, last_name, email):
    """Two letters for an avatar: first and last name, otherwise the start of the email."""
    letters = ((first_name or "")[:1] + (last_name or "")[:1]).strip()
    return (letters or (email or "?")[:2]).upper()


HUES = (140, 35, 175, 95, 20, 160, 60)  # greens, sand, sage and clay: the colours of the brand


def avatar_hue(seed):
    """A stable colour per user or lot, so placeholders differ but never change."""
    return HUES[int(seed or 0) % len(HUES)]


app.jinja_env.filters["money"] = money
app.jinja_env.filters["dt"] = format_datetime
app.jinja_env.filters["date"] = lambda value: format_datetime(value, with_time=False)
app.jinja_env.globals.update(initials=initials, avatar_hue=avatar_hue, categories=media.CATEGORIES,
                             conditions=media.CONDITIONS, max_photos=media.MAX_PHOTOS)
app.jinja_env.filters["stars"] = lambda value: "★" * max(0, min(5, int(round(value or 0)))) + \
    "☆" * (5 - max(0, min(5, int(round(value or 0)))))


def mask_email(email):
    """'a***@e***.com' so other users can tell people apart without seeing the address."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return (local[:1] or "?") + "***"
    name, dot, tld = domain.rpartition(".")
    return f"{local[:1]}***@{(name or tld)[:1]}***{dot}{tld if name else ''}"


def public_name(first_name, last_name, email):
    """'Aigerim K.' when the user gave a name, otherwise a masked email. Never the full address."""
    first = (first_name or "").strip()
    last = (last_name or "").strip()
    if first:
        return f"{first} {last[:1]}." if last else first
    return mask_email(email)


app.jinja_env.globals["public_name"] = public_name
app.jinja_env.filters["mask_email"] = mask_email


@app.errorhandler(403)
def forbidden(error):
    return render_template("error.html", code=403, message=error.description), 403


@app.errorhandler(429)
def too_many_requests(error):
    return render_template("error.html", code=429, message=error.description), 429


@app.errorhandler(413)
def too_large(_error):
    flash("The photo must be 3 MB or smaller.", "error")
    return redirect(request.referrer or url_for("home"))


@app.route("/uploads/<path:name>")
def uploaded_photo(name):
    """Serve lot photos. Only names created by media.save_photo are allowed."""
    if not media.safe_name(name):
        abort(404)
    return send_from_directory(app.config["UPLOAD_FOLDER"], name, max_age=86400)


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


def matching_categories(query):
    """Category codes whose name contains the search text, in English, Russian or Kazakh."""
    text = query.casefold()
    return [code for code, label in media.CATEGORIES.items()
            if any(text in i18n.gettext(lang, label).casefold() for lang in i18n.LANGUAGES)]


def matching_sellers(database, query, limit=6):
    """Members whose first or last name contains the search text and who have listed at least one lot.

    Only names are searched, never emails, so the search cannot be used to find out who has an account."""
    pattern = like_pattern(query)
    return database.execute(
        "SELECT users.id, users.first_name, users.last_name, users.email, COUNT(lots.id) AS lot_count, "
        "SUM(lots.status = 'active') AS live_count FROM users JOIN lots ON lots.seller_id = users.id "
        "WHERE users.role = 'user' AND users.is_blocked = 0 "
        "AND (users.first_name LIKE ? ESCAPE '\\' OR users.last_name LIKE ? ESCAPE '\\' "
        "OR (users.first_name || ' ' || users.last_name) LIKE ? ESCAPE '\\') "
        "GROUP BY users.id ORDER BY live_count DESC, users.first_name LIMIT ?",
        (pattern, pattern, pattern, limit)).fetchall()


PAGE_SIZE = 12
# Sort options for the home page: label and a fixed ORDER BY (never built from user text).
SORTS = {
    "ending": ("Ending soonest", "closes_at, id"),
    "newest": ("Newly listed", "id DESC"),
    "price_asc": ("Price: low to high", "current_price, id"),
    "price_desc": ("Price: high to low", "current_price DESC, id"),
    "popular": ("Most bids", "bid_count DESC, closes_at"),
}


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
    category = request.args.get("category", "").strip().lower()
    if category and category not in media.CATEGORIES:
        flash("Unknown category; showing every category.", "error")
        category = ""
    timing = request.args.get("timing", "").strip().lower()
    if timing not in ("", "express", "standard", "long_term"):
        timing = ""
    condition = request.args.get("condition", "").strip().lower()
    if condition not in media.CONDITIONS:
        condition = ""
    sort = request.args.get("sort", "").strip().lower()
    if sort not in SORTS:
        sort = ""
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1

    sql = ("SELECT id, title, current_price, closes_at, status, accepts_swaps, category, photo, seller_id, "
           "item_condition, buy_now_price, "
           "(SELECT COUNT(*) FROM bids WHERE bids.lot_id = lots.id) AS bid_count, "
           "EXISTS (SELECT 1 FROM swap_offers WHERE swap_offers.lot_id = lots.id "
           "AND swap_offers.status = 'accepted') AS swapped FROM lots WHERE 1 = 1")
    params = []
    if swaps_only:
        sql += " AND accepts_swaps = 1"
    if category:
        sql += " AND category = ?"
        params.append(category)
    if condition:
        sql += " AND item_condition = ?"
        params.append(condition)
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
        # One search box finds lots by title, description, seller name or category name.
        pattern = like_pattern(query)
        conditions = ["title LIKE ? ESCAPE '\\'", "description LIKE ? ESCAPE '\\'",
                      "seller_id IN (SELECT id FROM users WHERE first_name LIKE ? ESCAPE '\\' "
                      "OR last_name LIKE ? ESCAPE '\\' OR (first_name || ' ' || last_name) LIKE ? ESCAPE '\\')"]
        params.extend([pattern] * 5)
        found_categories = matching_categories(query)
        if found_categories:
            conditions.append("category IN (%s)" % ", ".join("?" * len(found_categories)))
            params.extend(found_categories)
        sql += " AND (" + " OR ".join(conditions) + ")"
    # Soonest-closing first for live auctions; most recently closed first otherwise.
    if sort:
        sql += " ORDER BY " + SORTS[sort][1]
    else:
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
                remaining = (_("{d}d {h}h left", d=days, h=hours) if days
                             else _("{h}h {m}m left", h=hours, m=remainder // 60))
            except ValueError:
                remaining = _("Time unavailable")
        # Time category from the teammate's auction_categories module: Express / Standard / Long-term.
        timing_info = classify_auction(lot["closes_at"]) if lot["status"] == "active" else None
        if timing and (timing_info is None or timing_info["code"] != timing):
            continue
        lot_rows.append({"lot": lot, "remaining": remaining, "timing": timing_info})
    filters = {
        "status": status, "q": query, "swaps": swaps_only, "category": category, "timing": timing,
        "condition": condition, "sort": sort,
        "min_price": request.args.get("min_price", "").strip() if min_price is not None else "",
        "max_price": request.args.get("max_price", "").strip() if max_price is not None else "",
    }
    is_filtered = (status != "active" or bool(query) or min_price is not None or max_price is not None
                   or swaps_only or bool(category) or bool(timing) or bool(condition))
    total = len(lot_rows)
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = min(page, pages)
    lot_rows = lot_rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    counts = dict(get_db().execute("SELECT category, COUNT(*) FROM lots WHERE status = 'active' GROUP BY category"))
    sellers = matching_sellers(get_db(), query) if query else []
    search_categories = matching_categories(query) if query else []
    return render_template("home.html", lots=lot_rows, filters=filters, statuses=LOT_STATUSES,
                           sellers=sellers, search_categories=search_categories,
                           is_filtered=is_filtered, category_counts=counts, total=total, page=page, pages=pages,
                           sorts=SORTS,
                           favorites=social.favorite_ids(get_db(), session.get("user_id")))


def member_form_problem(first_name, last_name, email, password):
    """The first problem with a new member's details, or None. Used by registration and the admin form."""
    if not first_name or not last_name:
        return "Enter your first and last name."
    if len(first_name) > 100 or len(last_name) > 100:
        return "Name fields must be 100 characters or fewer."
    if not email or "@" not in email or len(email) > 254:
        return "Enter a valid email address."
    if len(password) < 8:
        return "Password must be at least 8 characters."
    return None


@app.route("/register", methods=("GET", "POST"))
def register():
    if request.method == "POST":
        first_name = request.form.get("first_name", "").strip()
        last_name = request.form.get("last_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        problem = member_form_problem(first_name, last_name, email, password)
        if problem:
            flash(problem, "error")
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


LOCKED_MESSAGE = "Too many failed attempts. Wait 15 minutes or reset your password."
IP_LIMIT_MESSAGE = "Too many failed sign-in attempts from your network. Wait 15 minutes and try again."


def abort_if_ip_limited():
    if auth.ip_blocked(get_db(), auth.client_ip()):
        abort(429, description=IP_LIMIT_MESSAGE)


def start_session(user_id, method):
    """Log the user in with a brand-new cookie and server-side session (no session fixation)."""
    database = get_db()
    lang = session.get("lang")
    session.clear()
    session["user_id"] = user_id
    session["sid"] = auth.create_session(database, user_id)
    if lang:
        session["lang"] = lang   # keep the chosen language after logging in
    auth.log_event(database, "login_success", user_id=user_id, details=method)
    database.commit()


@app.route("/login", methods=("GET", "POST"))
def login():
    if request.method == "POST":
        abort_if_ip_limited()
        database = get_db()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        ip = auth.client_ip()
        # The attempt is counted before the password is checked (see auth.py): 5 per email from one IP,
        # 30 per email from all IPs, 20 per IP. Unknown emails are counted like real ones, so the
        # pause does not reveal which accounts exist.
        attempt = auth.begin_attempt(database, email, ip, auth.is_known_device(database, email))
        if attempt is None:
            auth.log_event(database, "login_throttled", email=email)
            database.commit()
            flash(LOCKED_MESSAGE, "error")
            return render_template("login.html"), 429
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
                lang = session.get("lang")
                session.clear()
                if lang:
                    session["lang"] = lang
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
            session.pop("pending_2fa_user_id", None)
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


RESET_LIFETIME = timedelta(minutes=30)
# At most this many reset e-mails per address in 15 minutes, so the form cannot be used to flood a mailbox.
RESET_EMAILS_PER_WINDOW = 3


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def reset_link(token):
    """The reset link. It must not come from the request's Host header (password reset poisoning):
    SITE_URL is used, or a trusted host list; without either, only a local development host is accepted."""
    path = url_for("reset_password", token=token)
    if app.config["SITE_URL"]:
        return app.config["SITE_URL"] + path
    if app.config.get("TRUSTED_HOSTS") or request.host.split(":")[0] in ("localhost", "127.0.0.1"):
        return url_for("reset_password", token=token, _external=True)
    return None


@app.route("/forgot-password", methods=("GET", "POST"))
def forgot_password():
    if request.method == "POST":
        database = get_db()
        email = request.form.get("email", "").strip().lower()
        user = database.execute("SELECT id FROM users WHERE email = ? AND is_blocked = 0", (email,)).fetchone()
        recent = 0
        if user:
            # A link lives 30 minutes, so links created in the last 15 minutes expire after now + 15 minutes.
            recent = database.execute(
                "SELECT COUNT(*) FROM password_resets WHERE user_id = ? AND expires_at > ?",
                (user["id"], (datetime.now(timezone.utc) + RESET_LIFETIME / 2).isoformat())).fetchone()[0]
        if user and recent < RESET_EMAILS_PER_WINDOW:
            token = secrets.token_urlsafe(32)
            link = reset_link(token)
            if link is None:
                app.logger.error("Password reset not sent: set SITE_URL (or TRUSTED_HOSTS) on this server.")
            else:
                database.execute("INSERT INTO password_resets (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                                 (token_hash(token), user["id"],
                                  (datetime.now(timezone.utc) + RESET_LIFETIME).isoformat()))
                auth.log_event(database, "password_reset_requested", user_id=user["id"])
                database.commit()
                mailer.send(email, "Reset your Mini Auction password",
                            f"Open this link within 30 minutes to choose a new password:\n{link}\n\n"
                            "If you did not ask for this, ignore this message.")
        # Same answer either way, so the form does not reveal which emails have accounts.
        flash("If that email has an account, a reset link is on its way. It works for 30 minutes.", "success")
        return redirect(url_for("login"))
    return render_template("forgot_password.html", mail_configured=bool(os.environ.get("MAIL_SERVER")))


@app.route("/reset-password/<token>", methods=("GET", "POST"))
def reset_password(token):
    database = get_db()
    row = database.execute("SELECT * FROM password_resets WHERE token_hash = ?", (token_hash(token),)).fetchone()
    if row is None or row["used"] or datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
        flash("This reset link is invalid or has expired. Ask for a new one.", "error")
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
        else:
            user_id = row["user_id"]
            database.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                             (generate_password_hash(password), user_id))
            database.execute("UPDATE password_resets SET used = 1 WHERE user_id = ?", (user_id,))
            email = database.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()["email"]
            # A new password ends every session and cancels known-device cookies (someone may have had
            # the old password); earlier wrong passwords for this email no longer count.
            auth.revoke_other_sessions(database, user_id)
            database.execute("DELETE FROM login_failures WHERE email = ? AND kind = ?", (email, auth.PASSWORD))
            notifications.create_notification(
                database, user_id, "Your password was reset. If this was not you, contact an administrator now.")
            auth.log_event(database, "password_reset", user_id=user_id)
            database.commit()
            flash("Password changed. You can log in now.", "success")
            return redirect(url_for("login"))
    return render_template("reset_password.html", token=token)


@app.post("/logout")
@login_required
def logout():
    database = get_db()
    # Revoke the server-side session, so a copy of this cookie no longer works anywhere.
    auth.revoke_session(database, session.get("sid"))
    auth.log_event(database, "logout", user_id=session["user_id"])
    database.commit()
    lang = session.get("lang")
    session.clear()
    if lang:
        session["lang"] = lang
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
    if require_password and not check_password_throttled(user, request.form.get("password", "")):
        return False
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


def check_password_throttled(user, password, wrong_message="The password is not correct."):
    """Check the signed-in user's password with the same limit as the login page, so a stolen
    session gives no extra guesses. Flashes and returns False when it is wrong or locked."""
    database = get_db()
    ip = auth.client_ip()
    attempt = auth.begin_attempt(database, user["email"], ip)
    if attempt is None:
        flash(LOCKED_MESSAGE, "error")
        return False
    if not check_password_hash(user["password_hash"], password):
        auth.log_event(database, "security_check_failed", user_id=user["id"], details="password")
        database.commit()
        flash(wrong_message, "error")
        return False
    auth.password_step_succeeded(database, attempt)
    database.commit()
    return True


EVENT_LABELS = {
    "account_created": "Account created", "login_password_ok": "Password accepted, waiting for the 2FA code",
    "login_success": "Logged in", "login_failed": "Failed log-in", "2fa_failed": "Wrong 2FA code",
    "2fa_throttled": "2FA paused after too many attempts", "recovery_code_used": "Recovery code used",
    "logout": "Logged out", "password_reset_requested": "Password reset requested",
    "password_reset": "Password reset", "password_changed": "Password changed",
    "security_check_failed": "Failed security check", "2fa_enabled": "2FA turned on",
    "2fa_disabled": "2FA turned off", "recovery_codes_regenerated": "New recovery codes",
    "other_sessions_revoked": "Other sessions logged out", "admin_block_user": "Admin: user blocked",
    "admin_unblock_user": "Admin: user unblocked", "admin_reset_2fa": "Admin: 2FA reset",
    "admin_dismiss_report": "Admin: report dismissed", "admin_delete_lot": "Admin: lot deleted",
    "admin_create_user": "Admin: member account created", "admin_update_lot": "Admin: lot edited",
}
app.jinja_env.globals["event_label"] = lambda code: _(EVENT_LABELS[code]) if code in EVENT_LABELS else code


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
    flash("Logged out of all other sessions.", "success")
    return redirect(url_for("account_security"))


@app.route("/lots/<int:lot_id>")
def lot_detail(lot_id):
    database = get_db()
    lot = database.execute(
        "SELECT lots.*, users.email AS seller_email, users.first_name AS seller_first, "
        "users.last_name AS seller_last FROM lots "
        "JOIN users ON lots.seller_id = users.id WHERE lots.id = ?", (lot_id,)
    ).fetchone()
    if lot is None:
        return render_template("not_found.html"), 404
    bids = database.execute(
        "SELECT bids.id, bids.amount, bids.created_at, bids.bidder_id, users.email AS bidder_email, "
        "users.first_name AS bidder_first, users.last_name AS bidder_last FROM bids "
        "JOIN users ON bids.bidder_id = users.id WHERE bids.lot_id = ? "
        "ORDER BY bids.amount DESC, bids.id ASC", (lot_id,)
    ).fetchall()
    swap = swaps.accepted_offer(database, lot_id)
    offers = my_offer = None
    if session.get("user_id"):
        if lot["seller_id"] == session["user_id"]:
            offers = swaps.offers_for_lot(database, lot_id)  # only the seller sees every offer
        else:
            my_offer = swaps.latest_offer_by(database, lot_id, session["user_id"])
    winner = None
    if lot["status"] == "closed" and bids and not swap:
        winner = database.execute("SELECT id, email, first_name, last_name FROM users WHERE id = ?", (database.execute(
            "SELECT bidder_id FROM bids WHERE lot_id = ? ORDER BY amount DESC, id ASC LIMIT 1", (lot_id,)
        ).fetchone()[0],)).fetchone()
    deposit = None
    if session.get("user_id"):
        deposit = database.execute("SELECT status, amount FROM deposits WHERE lot_id = ? AND user_id = ?",
                                  (lot_id, session["user_id"])).fetchone()
    viewer_id = session.get("user_id")
    # Count a view once per browser session, and never the seller's own visits.
    seen = session.get("seen_lots", [])
    if lot_id not in seen and viewer_id != lot["seller_id"]:
        database.execute("UPDATE lots SET views = views + 1 WHERE id = ?", (lot_id,))
        database.commit()
        session["seen_lots"] = (seen + [lot_id])[-200:]
    top = bidding.winning_bid(database, lot_id)
    viewer_role = None
    if viewer_id:
        row = database.execute("SELECT role, totp_enabled FROM users WHERE id = ?", (viewer_id,)).fetchone()
        viewer_role = row["role"] if row else None
        if viewer_role == "admin" and not admin_powers_allowed(row):
            # Same gate as the admin page: an admin without 2FA sees no more personal data than anyone.
            viewer_role = "admin_without_2fa"
    winner_id = social.lot_winner_id(database, lot)
    return render_template("lot_detail.html", lot=lot, bids=bids, winner=winner, deposit=deposit,
                           photos=media.lot_photos(database, lot_id),
                           questions=database.execute(
                               "SELECT lot_questions.*, users.first_name, users.last_name, users.email FROM lot_questions "
                               "JOIN users ON users.id = lot_questions.asker_id WHERE lot_id = ? ORDER BY id",
                               (lot_id,)).fetchall(),
                           watchers=database.execute("SELECT COUNT(*) FROM favorites WHERE lot_id = ?",
                                                     (lot_id,)).fetchone()[0],
                           my_auto=bidding.auto_bid(database, lot_id, viewer_id) if viewer_id else None,
                           leading=bool(top and viewer_id and top["bidder_id"] == viewer_id),
                           buy_now_open=bidding.buy_now_available(database, lot),
                           reserve_met=bool(top and lot["reserve_price"] and top["amount"] >= lot["reserve_price"]),
                           winner_id=winner_id, viewer_role=viewer_role,
                           already_reported=bool(viewer_id) and database.execute(
                               "SELECT 1 FROM lot_reports WHERE lot_id = ? AND reporter_id = ?",
                               (lot_id, viewer_id)).fetchone() is not None,
                           deposit_amount=wallet.deposit_amount(lot["start_price"]),
                           swap=swap, offers=offers, my_offer=my_offer,
                           is_favorite=bool(viewer_id) and social.is_favorite(database, viewer_id, lot_id),
                           can_rate=social.can_rate(database, lot, viewer_id),
                           rating=social.rating_for_lot(database, lot_id),
                           seller_stats=social.seller_stats(database, lot["seller_id"]),
                           payout=wallet.sale_payout(database, lot_id))


@app.route("/lots/<int:lot_id>/live")
def lot_live(lot_id):
    """Small JSON snapshot the lot page polls, so the price and timer update without a reload."""
    database = get_db()
    lot = database.execute("SELECT id, status, current_price, bid_step, start_price, closes_at FROM lots "
                           "WHERE id = ?", (lot_id,)).fetchone()
    if lot is None:
        abort(404)
    bid_count = database.execute("SELECT COUNT(*) FROM bids WHERE lot_id = ?", (lot_id,)).fetchone()[0]
    minimum = lot["current_price"] + lot["bid_step"] if bid_count else lot["start_price"]
    return jsonify(status=lot["status"], current_price=round(lot["current_price"], 2), bid_count=bid_count,
                   minimum_bid=round(minimum, 2), closes_at=lot["closes_at"])


def parse_lot_extras(form, start_price):
    """Condition, reserve price and Buy now price from the lot form. Raises ValueError with a message."""
    condition = (form.get("item_condition") or "used").strip()
    if condition not in media.CONDITIONS:
        raise ValueError("Choose the item's condition from the list.")

    def optional_price(name, label):
        raw = (form.get(name) or "").strip()
        if not raw:
            return None
        try:
            value = round(float(raw), 2)
        except ValueError:
            raise ValueError(f"{label} must be a number.") from None
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{label} must be greater than zero.")
        return value

    reserve = optional_price("reserve_price", "Reserve price")
    buy_now_price = optional_price("buy_now_price", "Buy now price")
    if reserve is not None and reserve <= start_price:
        raise ValueError("The reserve price must be higher than the starting price (or left empty).")
    if buy_now_price is not None and buy_now_price <= start_price:
        raise ValueError("The Buy now price must be higher than the starting price.")
    if reserve is not None and buy_now_price is not None and buy_now_price < reserve:
        raise ValueError("The Buy now price cannot be lower than the reserve price.")
    return condition, reserve, buy_now_price


def uploaded_files():
    """Photos from the form: the 'photos' field (several files) and the older single 'photo' field."""
    return request.files.getlist("photos") + request.files.getlist("photo")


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
        try:
            category = media.parse_category(request.form.get("category"))
            photos = media.read_photos(uploaded_files())
            condition, reserve, buy_now_price = parse_lot_extras(request.form, start_price if math.isfinite(start_price) else 0)
            problem = None
        except ValueError as error:
            problem = str(error)
        if problem:
            flash(problem, "error")
        elif not title:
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
            cursor = get_db().execute(
                "INSERT INTO lots (seller_id, title, description, start_price, bid_step, current_price, closes_at, "
                "accepts_swaps, category, item_condition, reserve_price, buy_now_price) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session["user_id"], title, description, start_price, bid_step, start_price, closes_at.isoformat(),
                 accepts_swaps, category, condition, reserve, buy_now_price),
            )
            media.add_lot_photos(get_db(), cursor.lastrowid, photos, app.config["UPLOAD_FOLDER"])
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
        try:
            category = media.parse_category(request.form.get("category"))
            photos = media.read_photos(uploaded_files())
            problem = None
        except ValueError as error:
            problem = str(error)
        remove_ids = {int(value) for value in request.form.getlist("remove_photos") if value.isdigit()}
        if problem:
            flash(problem, "error")
        elif not title or not description:
            flash("Title and description are required.", "error")
        elif not closing or closing <= datetime.now(timezone.utc):
            flash("Closing time must be a valid future time.", "error")
        else:
            try:
                price, step = float(request.form.get("start_price", "")), float(request.form.get("bid_step", ""))
            except (TypeError, ValueError):
                price = step = 0
            extras_error = None
            if math.isfinite(price) and math.isfinite(step) and price > 0 and step > 0:
                try:
                    condition, reserve, buy_now_price = parse_lot_extras(request.form, price)
                except ValueError as error:
                    extras_error = str(error)
            if not math.isfinite(price) or not math.isfinite(step) or price <= 0 or step <= 0:
                flash("Start price and bid step must be greater than zero.", "error")
            elif extras_error:
                flash(extras_error, "error")
            else:
                database = get_db()
                kept = len([row for row in media.lot_photos(database, lot_id) if row["id"] not in remove_ids])
                if kept + len(photos) > media.MAX_PHOTOS:
                    flash(f"A lot can have up to {media.MAX_PHOTOS} photos. Remove some before adding more.", "error")
                    return render_template("new_lot.html", lot=lot, editing=True,
                                           photos=media.lot_photos(database, lot_id))
                database.execute(
                    "UPDATE lots SET title = ?, description = ?, start_price = ?, bid_step = ?, "
                    "current_price = ?, closes_at = ?, accepts_swaps = ?, category = ?, item_condition = ?, "
                    "reserve_price = ?, buy_now_price = ? WHERE id = ? AND seller_id = ?",
                    (title, description, price, step, price, closing.isoformat(), accepts_swaps, category,
                     condition, reserve, buy_now_price, lot_id, session["user_id"]),
                )
                media.remove_lot_photos(database, lot_id, remove_ids, app.config["UPLOAD_FOLDER"])
                media.add_lot_photos(database, lot_id, photos, app.config["UPLOAD_FOLDER"])
                database.commit()
                flash("Changes saved.", "success")
                return redirect(url_for("my_lots"))
    return render_template("new_lot.html", lot=lot, editing=True, photos=media.lot_photos(get_db(), lot_id))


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
        media.remove_lot_photos(database, lot_id, None, app.config["UPLOAD_FOLDER"])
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
    raw_max = request.form.get("max_amount", "").strip()
    max_amount = None
    if raw_max:
        try:
            max_amount = round(float(raw_max), 2)
            if not math.isfinite(max_amount) or max_amount <= 0:
                raise ValueError
        except ValueError:
            flash("The automatic maximum must be a number greater than zero.", "error")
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
            raise ValueError(f"Pay the {money(wallet.deposit_amount(lot['start_price']))} deposit before bidding on this lot.")
        result = bidding.place_bid(database, lot, session["user_id"], amount, max_amount)
        database.commit()
        if result["outbid_by_auto"]:
            flash(f"Your bid was placed, but another bidder's automatic bid is higher. The current bid is "
                  f"{money(result['price'])}.", "error")
        elif result["extended"]:
            flash("Your bid was placed. The auction was extended by 2 minutes.", "success")
        elif max_amount is not None:
            flash(f"Your bid was placed. We will bid for you up to {money(max_amount)}.", "success")
        else:
            flash("Your bid was placed.", "success")
    except ValueError as error:
        database.rollback()
        flash(str(error), "error")
    except sqlite3.Error:
        database.rollback()
        flash("We could not place your bid. Please try again.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.post("/lots/<int:lot_id>/buy-now")
@user_required
def buy_now(lot_id):
    database = get_db()
    try:
        database.execute("BEGIN IMMEDIATE")
        lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
        if not lot:
            raise ValueError("This lot does not exist.")
        if lot["status"] != "active" or datetime.fromisoformat(lot["closes_at"]) <= datetime.now(timezone.utc):
            raise ValueError("This lot is not active.")
        if lot["seller_id"] == session["user_id"]:
            raise ValueError("You cannot buy your own lot.")
        price = bidding.buy_now(database, lot, session["user_id"])
        database.commit()
        flash(f"You bought '{lot['title']}' for {money(price)}. Arrange the hand-over with the seller.", "success")
    except ValueError as error:
        database.rollback()
        flash(str(error), "error")
    except sqlite3.Error:
        database.rollback()
        flash("We could not complete the purchase. Please try again.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.post("/lots/<int:lot_id>/questions")
@user_required
def ask_question(lot_id):
    database = get_db()
    lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
    if lot is None:
        abort(404)
    text = request.form.get("question", "").strip()
    if lot["seller_id"] == session["user_id"]:
        flash("You cannot ask a question about your own lot.", "error")
    elif lot["status"] != "active":
        flash("Questions can only be asked while the auction is live.", "error")
    elif not text or len(text) > 500:
        flash("Write a question of up to 500 characters.", "error")
    else:
        database.execute("INSERT INTO lot_questions (lot_id, asker_id, question) VALUES (?, ?, ?)",
                         (lot_id, session["user_id"], text))
        notifications.create_notification(database, lot["seller_id"], f"New question about '{lot['title']}': {text[:80]}",
                                          lot_id=lot_id)
        database.commit()
        flash("Your question was sent to the seller.", "success")
    return redirect(url_for("lot_detail", lot_id=lot_id) + "#questions")


@app.post("/questions/<int:question_id>/answer")
@user_required
def answer_question(question_id):
    database = get_db()
    question = database.execute("SELECT lot_questions.*, lots.seller_id, lots.title FROM lot_questions "
                                "JOIN lots ON lots.id = lot_questions.lot_id WHERE lot_questions.id = ?",
                                (question_id,)).fetchone()
    if question is None:
        abort(404)
    if question["seller_id"] != session["user_id"]:
        abort(403, description="Only the seller can answer questions about this lot.")
    text = request.form.get("answer", "").strip()
    if not text or len(text) > 1000:
        flash("Write an answer of up to 1000 characters.", "error")
    else:
        database.execute("UPDATE lot_questions SET answer = ?, answered_at = CURRENT_TIMESTAMP WHERE id = ?",
                         (text, question_id))
        notifications.create_notification(database, question["asker_id"],
                                          f"The seller answered your question about '{question['title']}'.",
                                          lot_id=question["lot_id"])
        database.commit()
        flash("Answer published.", "success")
    return redirect(url_for("lot_detail", lot_id=question["lot_id"]) + "#questions")


DEAL_STEPS = {"sent": ("pending", "seller"), "received": ("sent", "buyer")}


@app.post("/lots/<int:lot_id>/deal")
@user_required
def update_deal(lot_id):
    """Seller marks the item as handed over, then the buyer confirms they received it."""
    database = get_db()
    lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
    if lot is None:
        abort(404)
    step = request.form.get("step")
    if step not in DEAL_STEPS:
        abort(400, description="Unknown deal step.")
    required_status, who = DEAL_STEPS[step]
    buyer = social.lot_winner_id(database, lot)
    actor = lot["seller_id"] if who == "seller" else buyer
    if session["user_id"] != actor:
        abort(403, description="Only the seller can mark an item as sent, and only the buyer can confirm receipt.")
    if lot["deal_status"] != required_status:
        flash("This step is not available right now.", "error")
        return redirect(url_for("lot_detail", lot_id=lot_id))
    database.execute("UPDATE lots SET deal_status = ? WHERE id = ?", (step, lot_id))
    if step == "sent":
        notifications.create_notification(database, buyer, f"The seller marked '{lot['title']}' as handed over. "
                                          "Confirm when you have it.", lot_id=lot_id)
        flash("Marked as handed over. The buyer will be asked to confirm.", "success")
    else:
        notifications.create_notification(database, lot["seller_id"],
                                          f"The buyer confirmed receiving '{lot['title']}'.", lot_id=lot_id)
        flash("Thanks for confirming. You can now rate the seller.", "success")
    database.commit()
    return redirect(url_for("lot_detail", lot_id=lot_id))


REPORT_REASONS = {
    "prohibited": "Prohibited item",
    "fake": "Fake or misleading",
    "wrong_category": "Wrong category",
    "offensive": "Offensive content",
    "other": "Something else",
}
app.jinja_env.globals["report_reasons"] = REPORT_REASONS


@app.post("/lots/<int:lot_id>/report")
@user_required
def report_lot(lot_id):
    database = get_db()
    lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
    if lot is None:
        abort(404)
    reason = request.form.get("reason", "")
    details = request.form.get("details", "").strip()[:500]
    if lot["seller_id"] == session["user_id"]:
        flash("You cannot report your own lot.", "error")
    elif reason not in REPORT_REASONS:
        flash("Choose a reason for the report.", "error")
    else:
        try:
            database.execute("INSERT INTO lot_reports (lot_id, reporter_id, reason, details) VALUES (?, ?, ?, ?)",
                             (lot_id, session["user_id"], reason, details or None))
            database.commit()
            flash("Thanks. An administrator will review this lot.", "success")
        except sqlite3.IntegrityError:
            database.rollback()
            flash("You have already reported this lot.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id))


REMINDER_WINDOW = timedelta(hours=1)


def send_ending_soon_reminders(database):
    """One reminder per user and lot when a lot they saved or bid on has under an hour left."""
    now = datetime.now(timezone.utc)
    rows = database.execute(
        "SELECT lots.id, lots.title, people.user_id FROM lots JOIN ("
        "  SELECT lot_id, user_id FROM favorites UNION SELECT lot_id, bidder_id FROM bids) AS people "
        "ON people.lot_id = lots.id WHERE lots.status = 'active' AND lots.closes_at > ? AND lots.closes_at <= ? "
        "AND people.user_id <> lots.seller_id AND NOT EXISTS (SELECT 1 FROM lot_reminders r "
        "  WHERE r.lot_id = lots.id AND r.user_id = people.user_id)",
        (now.isoformat(), (now + REMINDER_WINDOW).isoformat())).fetchall()
    for row in rows:
        database.execute("INSERT OR IGNORE INTO lot_reminders (lot_id, user_id) VALUES (?, ?)", (row["id"], row["user_id"]))
        notifications.create_notification(database, row["user_id"], f"'{row['title']}' ends in less than an hour.",
                                          lot_id=row["id"])
    if rows:
        database.commit()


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
        flash(f"Enter an amount greater than zero and at most {money(wallet.MAX_TOP_UP)}.", "error")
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
    flash(f"Added {money(amount)} to your wallet. New balance: {money(balance)}.", "success")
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
        flash(f"Deposit of {money(amount)} paid. You can now bid on this lot.", "success")
    except ValueError as error:
        database.rollback()
        flash(str(error), "error")
    except sqlite3.Error:
        database.rollback()
        flash("We could not take the deposit. Please try again.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.route("/profile", methods=("GET", "POST"))
@login_required
def profile():
    """The signed-in member's own page: identity, activity, recent lots and bids, and account settings."""
    database = get_db()
    me = database.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "name":
            first = request.form.get("first_name", "").strip()
            last = request.form.get("last_name", "").strip()
            if not first or not last:
                flash("Enter your first and last name.", "error")
            elif len(first) > 100 or len(last) > 100:
                flash("Name fields must be 100 characters or fewer.", "error")
            else:
                database.execute("UPDATE users SET first_name = ?, last_name = ? WHERE id = ?", (first, last, me["id"]))
                database.commit()
                flash("Profile updated.", "success")
        elif action == "password":
            current, new = request.form.get("current_password", ""), request.form.get("new_password", "")
            if len(new) < 8:
                flash("The new password must be at least 8 characters.", "error")
            # Throttled like the login page, so a stolen session gives no extra password guesses.
            elif check_password_throttled(me, current, "Your current password is not correct."):
                database.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                                 (generate_password_hash(new), me["id"]))
                # Other devices (maybe someone who knew the old password) are logged out.
                auth.revoke_other_sessions(database, me["id"], session.get("sid"))
                auth.log_event(database, "password_changed", user_id=me["id"])
                database.commit()
                flash("Password changed. Your other sessions were logged out.", "success")
        else:
            abort(400, description="Unknown profile action.")
        return redirect(url_for("profile") + ("#security" if action == "password" else "#settings"))

    def count(sql):
        return database.execute(sql, (me["id"],)).fetchone()[0]

    won_sql = ("SELECT COUNT(*) FROM lots WHERE status = 'closed' AND "
               "(SELECT bidder_id FROM bids WHERE bids.lot_id = lots.id ORDER BY amount DESC, id ASC LIMIT 1) = ? "
               "AND NOT EXISTS (SELECT 1 FROM swap_offers WHERE swap_offers.lot_id = lots.id "
               "AND swap_offers.status = 'accepted')")
    stats = {
        "lots": count("SELECT COUNT(*) FROM lots WHERE seller_id = ?"),
        "active_lots": count("SELECT COUNT(*) FROM lots WHERE seller_id = ? AND status = 'active'"),
        "sold": count("SELECT COUNT(*) FROM lots WHERE seller_id = ? AND status = 'closed'"),
        "bids": count("SELECT COUNT(*) FROM bids WHERE bidder_id = ?"),
        "bid_lots": count("SELECT COUNT(DISTINCT lot_id) FROM bids WHERE bidder_id = ?"),
        "won": count(won_sql),
        "swaps": count("SELECT COUNT(*) FROM swap_offers WHERE offerer_id = ?"),
        "unread": notifications.unread_count(database, me["id"]),
        "favorites": count("SELECT COUNT(*) FROM favorites WHERE user_id = ?"),
        "earned": round(database.execute("SELECT COALESCE(SUM(amount), 0) FROM wallet_transactions "
                                         "WHERE user_id = ? AND kind = 'sale_payout'", (me["id"],)).fetchone()[0], 2),
    }
    rating = social.seller_stats(database, me["id"])
    held_total = wallet.user_deposits(database, me["id"])[1] if me["role"] == "user" else 0
    recent_lots = database.execute(
        "SELECT id, title, status, current_price, closes_at, photo FROM lots WHERE seller_id = ? ORDER BY id DESC LIMIT 4",
        (me["id"],)).fetchall()
    recent_bids = database.execute(
        "SELECT lots.id, lots.title, lots.status, lots.photo, MAX(bids.amount) AS my_bid, lots.current_price "
        "FROM bids JOIN lots ON lots.id = bids.lot_id WHERE bids.bidder_id = ? "
        "GROUP BY lots.id ORDER BY MAX(bids.id) DESC LIMIT 4", (me["id"],)).fetchall()
    return render_template("profile.html", me=me, stats=stats, held_total=held_total,
                           recent_lots=recent_lots, recent_bids=recent_bids, rating=rating,
                           reviews=social.seller_reviews(database, me["id"], limit=3))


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
            elif action == "dismiss_report":
                report_id = int(request.form.get("report_id", ""))
                database.execute("UPDATE lot_reports SET status = 'dismissed' WHERE id = ?", (report_id,))
                auth.log_event(database, "admin_dismiss_report", user_id=session["user_id"],
                               details=f"report {report_id}")
            elif action == "delete_lot":
                lot_id = int(request.form.get("lot_id", ""))
                lot = database.execute("SELECT id, title, photo FROM lots WHERE id = ?", (lot_id,)).fetchone()
                if lot:
                    media.remove_lot_photos(database, lot_id, None, app.config["UPLOAD_FOLDER"])
                    # Refund held deposits and clear deposit rows so the lot can be removed.
                    wallet.remove_lot_deposits(database, lot, "Lot removed")
                    swaps.remove_lot_offers(database, lot, "Lot removed")
                    auth.log_event(database, "admin_delete_lot", user_id=session["user_id"],
                                   details=f"lot {lot_id} '{lot['title']}'")
                database.execute("DELETE FROM bids WHERE lot_id = ?", (lot_id,))
                database.execute("DELETE FROM lots WHERE id = ?", (lot_id,))
            elif action == "create_user":
                # Create: an administrator opens an account for a member (for example at a campus event).
                first_name = request.form.get("first_name", "").strip()
                last_name = request.form.get("last_name", "").strip()
                email = request.form.get("email", "").strip().lower()
                password = request.form.get("password", "")
                problem = member_form_problem(first_name, last_name, email, password)
                if problem:
                    flash(problem, "error")
                    return redirect(url_for("admin") + "#add-member")
                try:
                    cursor = database.execute(
                        "INSERT INTO users (first_name, last_name, email, password_hash, role) "
                        "VALUES (?, ?, ?, ?, 'user')",
                        (first_name, last_name, email, generate_password_hash(password)))
                except sqlite3.IntegrityError:
                    database.rollback()
                    flash("A member with this email already exists.", "error")
                    return redirect(url_for("admin") + "#add-member")
                auth.log_event(database, "admin_create_user", user_id=session["user_id"],
                               details=f"new user {cursor.lastrowid} {email}")
                database.commit()
                flash(f"Account created for {email}.", "success")
                return redirect(url_for("admin"))
            elif action == "update_lot":
                # Update: fix a misleading title or a wrong category (moderation).
                lot_id = int(request.form.get("lot_id", ""))
                title = request.form.get("title", "").strip()
                category = request.form.get("category", "").strip().lower()
                if not title or len(title) > 120:
                    flash("Title must be between 1 and 120 characters.", "error")
                    return redirect(url_for("admin"))
                if category not in media.CATEGORIES:
                    flash("Choose a category from the list.", "error")
                    return redirect(url_for("admin"))
                changed = database.execute("UPDATE lots SET title = ?, category = ? WHERE id = ?",
                                           (title, category, lot_id)).rowcount
                if not changed:
                    abort(404)
                auth.log_event(database, "admin_update_lot", user_id=session["user_id"],
                               details=f"lot {lot_id} '{title}', {category}")
                database.commit()
                flash(f"Lot {title} updated.", "success")
                return redirect(url_for("admin"))
            else:
                abort(400, description="Unknown admin action.")
        except ValueError:
            abort(400, description="Invalid item ID.")
        database.commit()
        flash("Admin action completed.", "success")
        return redirect(url_for("admin"))
    users = database.execute(
        "SELECT id, email, first_name, last_name, is_blocked, balance, totp_enabled FROM users "
        "WHERE role = 'user' ORDER BY id").fetchall()
    events = database.execute(
        "SELECT security_events.*, users.email AS user_email FROM security_events "
        "LEFT JOIN users ON users.id = security_events.user_id ORDER BY security_events.id DESC LIMIT 50").fetchall()
    lots = database.execute("SELECT id, title, status, category, photo, current_price FROM lots ORDER BY id").fetchall()
    reports = database.execute(
        "SELECT lot_reports.*, lots.title, users.email AS reporter_email FROM lot_reports "
        "JOIN lots ON lots.id = lot_reports.lot_id JOIN users ON users.id = lot_reports.reporter_id "
        "WHERE lot_reports.status = 'open' ORDER BY lot_reports.id DESC").fetchall()
    return render_template("admin.html", users=users, lots=lots, stats=admin_stats(database), reports=reports,
                           events=events)


def admin_stats(database):
    """Numbers for the admin dashboard, including a check that every balance matches its history."""
    one = lambda sql, params=(): database.execute(sql, params).fetchone()[0] or 0
    by_status = dict(database.execute("SELECT status, COUNT(*) FROM lots GROUP BY status").fetchall())
    mismatched = database.execute(
        "SELECT users.email, users.balance, COALESCE(SUM(wallet_transactions.amount), 0) AS history "
        "FROM users LEFT JOIN wallet_transactions ON wallet_transactions.user_id = users.id "
        "WHERE users.role = 'user' GROUP BY users.id "
        "HAVING ABS(users.balance - COALESCE(SUM(wallet_transactions.amount), 0)) > 0.005").fetchall()
    return {
        "users": one("SELECT COUNT(*) FROM users WHERE role = 'user'"),
        "blocked": one("SELECT COUNT(*) FROM users WHERE role = 'user' AND is_blocked = 1"),
        "lots": sum(by_status.values()),
        "by_status": by_status,
        "swapped": one("SELECT COUNT(*) FROM swap_offers WHERE status = 'accepted'"),
        "bids": one("SELECT COUNT(*) FROM bids"),
        "sales_volume": round(one("SELECT SUM(amount) FROM wallet_transactions WHERE kind = 'sale_payout'"), 2),
        "held": round(one("SELECT SUM(amount) FROM deposits WHERE status = 'held'"), 2),
        "wallet_total": round(one("SELECT SUM(balance) FROM users WHERE role = 'user'"), 2),
        "by_category": database.execute(
            "SELECT category, COUNT(*) AS total, SUM(status = 'active') AS live FROM lots "
            "GROUP BY category ORDER BY total DESC").fetchall(),
        "top_sellers": database.execute(
            "SELECT users.id, users.email, users.first_name, users.last_name, COUNT(*) AS sales, "
            "SUM(wallet_transactions.amount) AS volume FROM wallet_transactions "
            "JOIN users ON users.id = wallet_transactions.user_id WHERE wallet_transactions.kind = 'sale_payout' "
            "GROUP BY users.id ORDER BY volume DESC LIMIT 5").fetchall(),
        "ledger_problems": mismatched,
    }


@app.post("/lots/<int:lot_id>/favorite")
@user_required
def toggle_favorite(lot_id):
    database = get_db()
    if database.execute("SELECT 1 FROM lots WHERE id = ?", (lot_id,)).fetchone() is None:
        abort(404)
    saved = social.toggle_favorite(database, session["user_id"], lot_id)
    database.commit()
    flash("Saved to your favorites." if saved else "Removed from your favorites.", "success")
    target = request.form.get("next", "")
    # Only local paths, so the form cannot redirect to another site.
    return redirect(target if target.startswith("/") and not target.startswith("//") else url_for("lot_detail", lot_id=lot_id))


@app.route("/favorites")
@user_required
def favorites():
    rows = get_db().execute(
        "SELECT lots.*, (SELECT COUNT(*) FROM bids WHERE bids.lot_id = lots.id) AS bid_count, "
        "EXISTS (SELECT 1 FROM swap_offers WHERE swap_offers.lot_id = lots.id AND swap_offers.status = 'accepted') "
        "AS swapped FROM favorites JOIN lots ON lots.id = favorites.lot_id WHERE favorites.user_id = ? "
        "ORDER BY lots.status = 'active' DESC, favorites.created_at DESC", (session["user_id"],)).fetchall()
    return render_template("favorites.html", lots=rows)


@app.post("/lots/<int:lot_id>/rate")
@user_required
def rate_seller(lot_id):
    database = get_db()
    lot = database.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
    if lot is None:
        abort(404)
    try:
        social.add_rating(database, lot, session["user_id"], request.form.get("stars"), request.form.get("comment"))
        database.commit()
        flash("Thanks, your review was published.", "success")
    except ValueError as error:
        database.rollback()
        flash(str(error), "error")
    except sqlite3.IntegrityError:
        database.rollback()
        flash("This lot has already been rated.", "error")
    return redirect(url_for("lot_detail", lot_id=lot_id) + "#review")


@app.route("/users/<int:user_id>")
def seller_page(user_id):
    """Public seller page: name (never the email), rating, sold count, live lots and reviews."""
    database = get_db()
    seller = database.execute("SELECT id, first_name, last_name, email, created_at FROM users "
                              "WHERE id = ? AND role = 'user'", (user_id,)).fetchone()
    if seller is None:
        abort(404)
    lots = database.execute(
        "SELECT lots.*, (SELECT COUNT(*) FROM bids WHERE bids.lot_id = lots.id) AS bid_count, 0 AS swapped "
        "FROM lots WHERE seller_id = ? AND status = 'active' ORDER BY closes_at", (user_id,)).fetchall()
    return render_template("seller.html", seller=seller, lots=lots, stats=social.seller_stats(database, user_id),
                           reviews=social.seller_reviews(database, user_id),
                           favorites=social.favorite_ids(database, session.get("user_id")))


@app.route("/my-sales")
@user_required
def my_sales():
    rows = get_db().execute(
        "SELECT lots.*, "
        "(SELECT amount FROM bids WHERE bids.lot_id = lots.id ORDER BY amount DESC, id ASC LIMIT 1) AS final_bid, "
        "(SELECT users.email FROM bids JOIN users ON users.id = bids.bidder_id WHERE bids.lot_id = lots.id "
        " ORDER BY bids.amount DESC, bids.id ASC LIMIT 1) AS buyer_email, "
        "(SELECT SUM(amount) FROM wallet_transactions WHERE wallet_transactions.lot_id = lots.id "
        " AND kind = 'sale_payout') AS payout, "
        "(SELECT item_title FROM swap_offers WHERE swap_offers.lot_id = lots.id AND status = 'accepted') AS swap_item, "
        "(SELECT stars FROM seller_ratings WHERE seller_ratings.lot_id = lots.id) AS stars, "
        "(SELECT MAX(amount) FROM bids WHERE bids.lot_id = lots.id) AS top_bid "
        "FROM lots WHERE seller_id = ? AND status IN ('closed', 'unsold') ORDER BY closes_at DESC",
        (session["user_id"],)).fetchall()
    total = round(sum(row["payout"] or 0 for row in rows), 2)
    return render_template("my_sales.html", sales=rows, total=total)


if __name__ == "__main__":
    init_db()
    # Debug mode shows code in the browser on errors, so it is off unless FLASK_DEBUG=1 is set.
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
