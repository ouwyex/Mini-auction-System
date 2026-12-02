"""Login protection that does not depend on the second factor.

* Throttling. Every login or 2FA attempt is written to login_failures *before* the password or
  code is checked (inside BEGIN IMMEDIATE, so parallel requests cannot all slip under the limit),
  and the row is removed again when the attempt succeeds. Three limits apply:
    - one IP address: IP_LIMIT attempts in WINDOW, then HTTP 429 for every account;
    - one email from one IP: PAIR_LIMIT attempts in WINDOW (stops guessing one account);
    - one email from all IPs: ACCOUNT_LIMIT attempts in ACCOUNT_WINDOW (stops spread-out guessing).
      Browsers where the user has logged in before carry a signed "known device" cookie; their
      password attempts count against a separate, higher cap (KNOWN_DEVICE_ACCOUNT_LIMIT), so a
      distributed attacker cannot lock the owner out. The cookie is bound to users.security_epoch,
      which revoke_other_sessions raises, so it can be cancelled. It never relaxes 2FA checks.
  Counting by email, not by account, means unknown emails behave exactly like real ones, and an
  attacker on another IP cannot lock the owner out with a handful of wrong passwords.
* Server-side sessions. The signed cookie only carries a random session token; the token's hash
  lives in user_sessions. Logging out revokes it, so a copied cookie stops working, and the user
  can see and end their sessions on other devices.
* Security log. Logins, failures, 2FA changes, session revocations and admin actions are stored
  in security_events and written to the "auction.security" logger.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import secrets

from flask import current_app, has_request_context, request
from itsdangerous import BadSignature, URLSafeTimedSerializer

logger = logging.getLogger("auction.security")

WINDOW = timedelta(minutes=15)
IP_LIMIT = 20
PAIR_LIMIT = 5
ACCOUNT_WINDOW = timedelta(hours=1)
ACCOUNT_LIMIT = 30
KNOWN_DEVICE_COOKIE = "known_device"
KNOWN_DEVICE_MAX_AGE = timedelta(days=180)
KNOWN_DEVICE_MAX_ACCOUNTS = 5
KNOWN_DEVICE_ACCOUNT_LIMIT = 100
# Account-wide cap for 2FA codes. Only second-factor attempts count here, so wrong passwords sent
# by an attacker cannot use up the allowance of the owner who has already proven the password.
SECOND_FACTOR_ACCOUNT_LIMIT = 30
PASSWORD = "password"
SECOND_FACTOR = "second_factor"
# Sessions end after this much inactivity, and in any case after the absolute lifetime.
SESSION_IDLE_TIMEOUT = timedelta(hours=12)
SESSION_MAX_AGE = timedelta(days=7)
# last_seen is refreshed at most this often, so normal browsing does not write on every request.
LAST_SEEN_PRECISION = timedelta(minutes=5)


def now():
    return datetime.now(timezone.utc)


def client_ip():
    return request.remote_addr or "unknown"


def hash_token(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


# --- Throttling -------------------------------------------------------------------------

def ip_blocked(database, ip):
    since = (now() - WINDOW).isoformat()
    count = database.execute(
        "SELECT COUNT(*) FROM login_failures WHERE ip = ? AND created_at > ?", (ip, since)
    ).fetchone()[0]
    return count >= IP_LIMIT


def _email_blocked(database, email, ip, known_device, kind):
    pair = database.execute(
        "SELECT COUNT(*) FROM login_failures WHERE email = ? AND ip = ? AND created_at > ?",
        (email, ip, (now() - WINDOW).isoformat()),
    ).fetchone()[0]
    if pair >= PAIR_LIMIT:
        return True
    since = (now() - ACCOUNT_WINDOW).isoformat()
    if kind == SECOND_FACTOR:
        codes = database.execute(
            "SELECT COUNT(*) FROM login_failures WHERE email = ? AND kind = ? AND created_at > ?",
            (email, SECOND_FACTOR, since),
        ).fetchone()[0]
        return codes >= SECOND_FACTOR_ACCOUNT_LIMIT
    if known_device:
        # Known devices have their own, higher cap instead of no limit at all, in case a cookie is stolen.
        known = database.execute(
            "SELECT COUNT(*) FROM login_failures WHERE email = ? AND kind = ? AND known_device = 1 AND created_at > ?",
            (email, PASSWORD, since),
        ).fetchone()[0]
        return known >= KNOWN_DEVICE_ACCOUNT_LIMIT
    total = database.execute(
        "SELECT COUNT(*) FROM login_failures WHERE email = ? AND kind = ? AND created_at > ?", (email, PASSWORD, since)
    ).fetchone()[0]
    return total >= ACCOUNT_LIMIT


def begin_attempt(database, email, ip, known_device=False, kind=PASSWORD):
    """Atomically check the limits and count this attempt.

    The per email+IP limit counts every kind of attempt; the account-wide limits count password
    and second-factor attempts separately.

    Returns the id of the attempt row (pass it to attempt_succeeded), or None when the email is
    locked for this IP. Commits, so the attempt stays counted even if the request dies later.
    """
    database.execute("BEGIN IMMEDIATE")
    try:
        if _email_blocked(database, email, ip, known_device, kind):
            database.rollback()
            return None
        attempt_id = database.execute(
            "INSERT INTO login_failures (email, ip, known_device, kind, created_at) VALUES (?, ?, ?, ?, ?)",
            (email, ip, 1 if known_device else 0, kind, now().isoformat()),
        ).lastrowid
        # Keep the table small: rows older than a day no longer affect any limit.
        database.execute("DELETE FROM login_failures WHERE created_at < ?", ((now() - timedelta(days=1)).isoformat(),))
        database.commit()
        return attempt_id
    except Exception:
        database.rollback()
        raise


def attempt_succeeded(database, attempt_id, email, ip):
    """A right password/code: forget this attempt and earlier failures for this email from this IP."""
    database.execute("DELETE FROM login_failures WHERE id = ? OR (email = ? AND ip = ?)", (attempt_id, email, ip))


def password_step_succeeded(database, attempt_id):
    """The password was right but 2FA is still to come: only this one attempt stops counting."""
    database.execute("DELETE FROM login_failures WHERE id = ?", (attempt_id,))


# --- Known devices ----------------------------------------------------------------------

def _device_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="known-device")


def _email_tag(email, epoch):
    # Only a hash goes into the cookie, so it does not reveal which accounts were used in this browser.
    # The epoch makes every cookie issued before the last security change worthless.
    return hashlib.sha256(f"known-device:{epoch}:{email}".encode("utf-8")).hexdigest()[:20]


def _epoch(database, email):
    row = database.execute("SELECT security_epoch FROM users WHERE email = ?", (email,)).fetchone()
    return None if row is None else row["security_epoch"]


def _known_tags():
    raw = request.cookies.get(KNOWN_DEVICE_COOKIE)
    if not raw:
        return []
    try:
        tags = _device_serializer().loads(raw, max_age=int(KNOWN_DEVICE_MAX_AGE.total_seconds()))
    except BadSignature:
        return []
    return [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []


def is_known_device(database, email):
    """True if this browser has a signed cookie from a successful login since the last security change.

    Only used for the password step: the second factor is never relaxed by this cookie.
    """
    epoch = _epoch(database, email)
    return epoch is not None and _email_tag(email, epoch) in _known_tags()


def remember_device(database, response, email):
    """After a full successful login, mark this browser as known for the email."""
    tag = _email_tag(email, _epoch(database, email))
    tags = [t for t in _known_tags() if t != tag][-(KNOWN_DEVICE_MAX_ACCOUNTS - 1):] + [tag]
    response.set_cookie(
        KNOWN_DEVICE_COOKIE, _device_serializer().dumps(tags), max_age=int(KNOWN_DEVICE_MAX_AGE.total_seconds()),
        httponly=True, samesite="Lax", secure=current_app.config["SESSION_COOKIE_SECURE"],
    )
    return response


# --- Security log -----------------------------------------------------------------------

def mask_email(email):
    """u***1@example.com: enough to tell people apart, not enough to collect their addresses."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return "***"
    return f"{local[0]}***{local[-1]}@{domain}" if len(local) > 2 else f"{local[:1]}***@{domain}"


def _clean(value, limit=200):
    """No newlines or other control characters, so user input cannot forge extra log lines."""
    if value is None:
        return None
    return "".join(ch if ch.isprintable() else "?" for ch in str(value))[:limit]


def log_event(database, event, user_id=None, email=None, details=None):
    """Store one security event. The caller commits.

    Text typed into the email box for an account that does not exist is not stored as is (people
    sometimes type their password there); a masked form plus a short hash still links repeated tries.
    """
    ip = client_ip() if has_request_context() else None
    if email and user_id is None and not database.execute(
            "SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        email = f"unknown {mask_email(email)} #{hashlib.sha256(email.encode('utf-8')).hexdigest()[:8]}"
    email, details, ip = _clean(email, 300), _clean(details), _clean(ip, 64)
    database.execute(
        "INSERT INTO security_events (user_id, email, event, ip, details, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, email, event, ip, details, now().isoformat()),
    )
    logger.info("%s user_id=%s email=%r ip=%r details=%r", event, user_id, email, ip, details)


def recent_events(database, user_id=None, limit=20):
    if user_id is None:
        return database.execute(
            "SELECT * FROM security_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return database.execute(
        "SELECT * FROM security_events WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)
    ).fetchall()


# --- Server-side sessions ---------------------------------------------------------------

def create_session(database, user_id):
    """Start a session record and return the random token to put in the signed cookie."""
    token = secrets.token_urlsafe(32)
    stamp = now().isoformat()
    database.execute(
        "INSERT INTO user_sessions (token_hash, user_id, ip, user_agent, created_at, last_seen) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (hash_token(token), user_id, client_ip(), (request.user_agent.string or "")[:200], stamp, stamp),
    )
    return token


def session_is_valid(database, user_id, token):
    """True if the cookie's token belongs to this user, is not revoked and has not timed out."""
    if not token:
        return False
    row = database.execute(
        "SELECT id, created_at, last_seen FROM user_sessions "
        "WHERE token_hash = ? AND user_id = ? AND revoked_at IS NULL",
        (hash_token(token), user_id),
    ).fetchone()
    if row is None:
        return False
    current = now()
    last_seen = datetime.fromisoformat(row["last_seen"])
    if current - last_seen > SESSION_IDLE_TIMEOUT or current - datetime.fromisoformat(row["created_at"]) > SESSION_MAX_AGE:
        database.execute("UPDATE user_sessions SET revoked_at = ? WHERE id = ?", (current.isoformat(), row["id"]))
        database.commit()
        return False
    if current - last_seen > LAST_SEEN_PRECISION:
        database.execute("UPDATE user_sessions SET last_seen = ? WHERE id = ?", (current.isoformat(), row["id"]))
        database.commit()
    return True


def revoke_session(database, token):
    if token:
        database.execute(
            "UPDATE user_sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
            (now().isoformat(), hash_token(token)),
        )


def revoke_other_sessions(database, user_id, keep_token=None):
    """End every session of the user except the current one, and cancel all known-device cookies.

    Called on every security change (2FA on/off/reset, "log out other sessions", blocking).
    Returns how many sessions were ended.
    """
    database.execute("UPDATE users SET security_epoch = security_epoch + 1 WHERE id = ?", (user_id,))
    return database.execute(
        "UPDATE user_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL AND token_hash <> ?",
        (now().isoformat(), user_id, hash_token(keep_token) if keep_token else ""),
    ).rowcount


def active_sessions(database, user_id, current_token=None):
    cutoff = (now() - SESSION_IDLE_TIMEOUT).isoformat()
    current_hash = hash_token(current_token) if current_token else None
    rows = database.execute(
        "SELECT token_hash, ip, user_agent, created_at, last_seen FROM user_sessions "
        "WHERE user_id = ? AND revoked_at IS NULL AND last_seen > ? ORDER BY last_seen DESC",
        (user_id, cutoff),
    ).fetchall()
    return [{"ip": r["ip"], "user_agent": r["user_agent"], "created_at": r["created_at"][:16].replace("T", " "),
             "last_seen": r["last_seen"][:16].replace("T", " "), "current": r["token_hash"] == current_hash}
            for r in rows]
