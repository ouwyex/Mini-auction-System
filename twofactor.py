"""Two-factor authentication (TOTP, RFC 6238) and login brute-force protection.

A user turns on 2FA from the Security page: the site creates a secret, shows it as a QR code
for an authenticator app (Google Authenticator, Microsoft Authenticator, Aegis, 1Password...),
and switches 2FA on only after the user types one valid code. At the same time the user gets
ten single-use recovery codes for the case when the phone is lost.

Wrong passwords and wrong codes both count towards one per-account limit: after
MAX_FAILED_ATTEMPTS failures in a row the account cannot log in for LOCKOUT_PERIOD.
"""
from base64 import b64encode
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
import time

import pyotp
import qrcode
import qrcode.image.svg

ISSUER = "Mini Auction"
# Accept the previous, current and next 30-second code so small clock drift does not lock users out.
VALID_WINDOW = 1
RECOVERY_CODE_COUNT = 10
# No 0/O or 1/I/L, so codes are easy to copy from paper. 10 characters from 31 symbols is ~49 bits.
RECOVERY_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_PERIOD = timedelta(minutes=15)
# How long the "password was right, now enter the code" step stays valid.
PENDING_LOGIN_SECONDS = 300


# --- TOTP -------------------------------------------------------------------------------

def new_secret():
    """A fresh random base32 secret (160 bits, as recommended by RFC 4226)."""
    return pyotp.random_base32(32)


def provisioning_uri(secret, email):
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)


def qr_code_data_uri(uri):
    """The otpauth:// URI as an SVG QR code in a data: URI, so no image file and no |safe is needed."""
    svg = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, border=2).to_string()
    return "data:image/svg+xml;base64," + b64encode(svg).decode("ascii")


def format_secret(secret):
    """Group the secret in blocks of four for people who type it in by hand."""
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


def normalize_code(raw):
    return "".join((raw or "").split()).replace("-", "").upper()


def matching_step(secret, code, now=None):
    """Return the 30-second time step the 6-digit code belongs to, or None if it is not valid now."""
    if not secret or len(code) != 6 or not code.isdigit():
        return None
    totp = pyotp.TOTP(secret)
    now = time.time() if now is None else now
    current = int(now // totp.interval)
    for step in range(current - VALID_WINDOW, current + VALID_WINDOW + 1):
        if hmac.compare_digest(totp.at(step * totp.interval), code):
            return step
    return None


def use_totp_code(database, user_id, secret, code):
    """Check a TOTP code and mark its time step as used, so the same code cannot be replayed.

    The conditional UPDATE makes the replay check safe even when two requests arrive at once.
    """
    step = matching_step(secret, normalize_code(code))
    if step is None:
        return False
    cursor = database.execute(
        "UPDATE users SET totp_last_step = ? WHERE id = ? AND (totp_last_step IS NULL OR totp_last_step < ?)",
        (step, user_id, step),
    )
    return cursor.rowcount == 1


# --- Recovery codes ---------------------------------------------------------------------

def _hash_recovery_code(code):
    # Recovery codes are long random values, so a fast hash is enough (no dictionary to attack).
    return hashlib.sha256(normalize_code(code).encode("ascii")).hexdigest()


def new_recovery_codes(database, user_id):
    """Replace the user's recovery codes; returns the plain codes to show exactly once."""
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    database.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user_id,))
    database.executemany(
        "INSERT INTO recovery_codes (user_id, code_hash) VALUES (?, ?)",
        [(user_id, _hash_recovery_code(code)) for code in codes],
    )
    return codes


def use_recovery_code(database, user_id, code):
    """Spend one unused recovery code. Each code works only once."""
    normalized = normalize_code(code)
    if len(normalized) != 10:
        return False
    cursor = database.execute(
        "UPDATE recovery_codes SET used_at = CURRENT_TIMESTAMP "
        "WHERE user_id = ? AND code_hash = ? AND used_at IS NULL",
        (user_id, _hash_recovery_code(normalized)),
    )
    return cursor.rowcount == 1


def recovery_codes_left(database, user_id):
    return database.execute(
        "SELECT COUNT(*) FROM recovery_codes WHERE user_id = ? AND used_at IS NULL", (user_id,)
    ).fetchone()[0]


def verify_second_factor(database, user, code):
    """Accept either a current authenticator code or an unused recovery code.

    Returns "totp", "recovery" or None. The caller commits the transaction.
    """
    if use_totp_code(database, user["id"], user["totp_secret"], code):
        return "totp"
    if use_recovery_code(database, user["id"], code):
        return "recovery"
    return None


# --- Turning 2FA on and off -------------------------------------------------------------

def start_setup(database, user_id):
    """Store a new secret that is not active yet; 2FA turns on only after a code is confirmed."""
    secret = new_secret()
    database.execute(
        "UPDATE users SET totp_secret = ?, totp_enabled = 0, totp_last_step = NULL WHERE id = ?",
        (secret, user_id),
    )
    return secret


def enable(database, user_id):
    database.execute("UPDATE users SET totp_enabled = 1 WHERE id = ?", (user_id,))
    return new_recovery_codes(database, user_id)


def disable(database, user_id):
    database.execute(
        "UPDATE users SET totp_secret = NULL, totp_enabled = 0, totp_last_step = NULL WHERE id = ?",
        (user_id,),
    )
    database.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user_id,))


# --- Brute-force protection -------------------------------------------------------------

def locked_until(user):
    """The end of the lockout as a datetime, or None if the account is not locked."""
    if not user["locked_until"]:
        return None
    try:
        until = datetime.fromisoformat(user["locked_until"])
    except ValueError:
        return None
    return until if until > datetime.now(timezone.utc) else None


def record_failure(database, user_id):
    """Count one wrong password or code; lock the account after too many in a row."""
    row = database.execute("SELECT failed_logins FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        return
    failures = row["failed_logins"] + 1
    if failures >= MAX_FAILED_ATTEMPTS:
        until = (datetime.now(timezone.utc) + LOCKOUT_PERIOD).isoformat()
        database.execute("UPDATE users SET failed_logins = 0, locked_until = ? WHERE id = ?", (until, user_id))
    else:
        database.execute("UPDATE users SET failed_logins = ? WHERE id = ?", (failures, user_id))
    database.commit()


def reset_failures(database, user_id):
    database.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE id = ?", (user_id,))
