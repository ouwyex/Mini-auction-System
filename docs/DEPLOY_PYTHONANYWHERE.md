# Putting the site online with PythonAnywhere (free)

The site is a Flask app with an SQLite file, so it needs a host that runs Python. PHP-only free hosts
such as InfinityFree cannot run it. A free PythonAnywhere "Beginner" account can: the site gets the
address `https://USERNAME.pythonanywhere.com`.

Limits of the free plan (checked on the PythonAnywhere help pages in December 2026): one web app,
512 MB of disk, 100 CPU-seconds a day, restricted outbound internet, and the web app stops after
one month unless you extend it on the **Web** tab. That is enough for a course project and a demo
for the teacher.

## 1. Create the account

Sign up at https://www.pythonanywhere.com and choose the free Beginner account. The user name becomes
part of the address, so pick something short.

## 2. Copy the code

Open **Consoles → Bash** and run:

```bash
git clone https://github.com/ouwyex/Mini-auction-System.git
cd Mini-auction-System
pip install --user -r requirements.txt
python seed.py        # once: demo users, lots and bids (skip it if you want an empty site)
```

`seed.py` deletes every row before loading the demo data. Run it only on the first day; later it
would delete real users.

## 3. Create the web app

1. Open the **Web** tab → **Add a new web app** → **Next** → **Manual configuration** → the newest
   Python 3 version → **Next**.
2. In the **Code** section open the **WSGI configuration file** link, delete everything in it and
   paste this (replace `USERNAME` and the secret):

```python
import os, sys

os.environ["SECRET_KEY"] = "paste-a-long-random-string-here"   # python -c "import secrets; print(secrets.token_hex(32))"
os.environ["BEHIND_PROXY"] = "1"                               # https links and secure cookies
os.environ["SESSION_COOKIE_SECURE"] = "1"                      # session cookie only over HTTPS (+ HSTS)
# Encrypts the 2FA secrets. Generate once and never change it, or every user's 2FA must be reset:
# python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
os.environ["TOTP_ENCRYPTION_KEY"] = "paste-the-generated-key-here"
# The site's own address. Password reset links are built from it, never from the request's Host
# header (which a visitor can fake). Without it no reset e-mail is sent on the server.
os.environ["SITE_URL"] = "https://USERNAME.pythonanywhere.com"
# Optional extra check: refuse requests for any other host name.
os.environ["TRUSTED_HOSTS"] = "USERNAME.pythonanywhere.com"

# Optional: real e-mail for password reset (for example Gmail with an app password).
# os.environ["MAIL_SERVER"] = "smtp.gmail.com"
# os.environ["MAIL_USERNAME"] = "you@gmail.com"
# os.environ["MAIL_PASSWORD"] = "the 16-letter app password"

path = "/home/USERNAME/Mini-auction-System"
if path not in sys.path:
    sys.path.insert(0, path)

from wsgi import application
```

3. In the **Static files** section add URL `/static/` with directory
   `/home/USERNAME/Mini-auction-System/static`.
4. Press the green **Reload** button and open `https://USERNAME.pythonanywhere.com`.

Never put the secret key, the 2FA encryption key or a mail password in the repository: they live
only in the WSGI file on the server. Keep a private copy of `TOTP_ENCRYPTION_KEY`: without it the
stored 2FA secrets cannot be read.

The demo admin (`admin@example.com`) must turn on two-factor authentication on the Security page
before the admin page opens, so have an authenticator app ready for the first log-in.

## 4. Updating the site later

```bash
cd ~/Mini-auction-System
git pull
```

Then press **Reload** on the Web tab. The database (`auction.db`) and uploaded photos (`uploads/`)
are not in Git, so updates keep every user, lot and bid.

## What works and what to know

- Users, lots, bids, wallets and photos are stored on the server and stay after a reload.
- Auctions close on the next page visit after their closing time, so no scheduled task is needed.
- Money is still play money: there is no payment provider, and the footer says so.
- If reset links never arrive and the error log says "Password reset not sent: set SITE_URL", the
  `SITE_URL` line is missing or misspelled in the WSGI file.
- Without `MAIL_SERVER` the reset link is written to the **error log** (Web tab → Log files), not
  e-mailed. Free accounts can only reach an allowlist of outside sites; if Gmail SMTP is refused,
  keep the log option.
- If something fails, the **error log** on the Web tab shows the Python traceback.
