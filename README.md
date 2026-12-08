# Mini Auction System

| | |
| --- | --- |
| Lecture day and time | Thursday, 08:00–11:00 |
| Group number and name | 9 — Mini Auction System |
| Team number | 9 |
| Project name | Mini Auction System (online auction) |
| Online demo | https://kenesovmiras.pythonanywhere.com |

An online auction for Kazakhstan: members list used items and sell them to the highest bidder. The winner's
money is held in advance, so every sale is paid. Built with Flask and SQLite for the course
INFT3107 Basics of Information Systems (team 9).

## Team

| Student ID | GitHub | Contribution |
| --- | --- | --- |
| 24B031665 | [ouwyex](https://github.com/ouwyex) | Systems Analyst and Requirements Lead: project foundation, requirements, analysis documents, acceptance tests |
| 24B032086 | [xlebur](https://github.com/xlebur) | Architecture and Security: two-factor log-in, server-side sessions, log-in limits, security log |
| 24B031900 | [fiswmsi](https://github.com/fiswmsi) | Testing, Analytics and Integration: QA requirement tests, final test suite |
| 24B031843 | [Kenesov-Miras](https://github.com/Kenesov-Miras) | Data and Database: schema, wallet and deposits, migrations, seed data, ER diagram |
| 22B030471 | [SDariya](https://github.com/SDariya) | Application and Development: SQL queries, notifications and time categories modules, combining app.py with two-factor log-in |

## Demo components

| Component | Status | Code |
| --- | --- | --- |
| 5 or more functions | Works | [app.py](app.py), [bidding.py](bidding.py), [wallet.py](wallet.py), [swaps.py](swaps.py) |
| Multi-language (English, Russian, Kazakh) | Works | [i18n.py](i18n.py), [translations/](translations/) |
| Search across lots, sellers and categories, filters and sorting | Works | [app.py](app.py) (`home`, `matching_sellers`, `matching_categories`) |
| Admin panel (create members, edit and delete lots, block users) | Works | [app.py](app.py) (`admin`), [templates/admin.html](templates/admin.html) |

Project documents (aim, objectives, competitors, SWOT): [docs/PROJECT_DOCUMENTS.md](docs/PROJECT_DOCUMENTS.md).
AI usage: [AI_USAGE.md](AI_USAGE.md). Settings: [.env.example](.env.example).

## Features

- **Lots:** up to 5 photos, a category, a condition, a start price, a bid step, a closing time, and an optional
  hidden reserve price and Buy now price. Sellers can edit or cancel a lot until it has bids.
- **Bidding:** manual bids or an automatic maximum (proxy bidding), a 10% entry deposit and a full reserve of
  every bid, so the winner can always pay. A bid in the last 30 seconds extends the auction by 2 minutes.
- **After the auction:** the seller is paid automatically, other bidders get their money back, the seller and
  buyer confirm the hand-over, and the buyer can rate the seller once.
- **Item swaps:** a seller can also accept another item instead of money.
- **Community:** favorites, public questions to the seller, seller pages with ratings, reports to the
  administrator, in-app notifications (outbid, won, sold, ending soon).
- **Search:** one search box finds lots by title or description, sellers by name and categories by name (in all
  three languages); filters (status, category, condition, price, time left, swaps), sorting and pages.
- **Interface:** English, Russian and Kazakh; light and dark theme; works on phones; prices in tenge (₸).
- **Accounts and security:** password reset by e-mail, two-factor authentication, log-in limits, active
  sessions and a security log (see [Security](#security)).
- **Administration:** add member accounts, edit a lot's title and category, block users, review reports,
  delete lots, reset a user's 2FA, statistics, a security log,
  and a check that every wallet balance equals its transaction history.

## Install and run

Requirements: Python 3.11 or newer.

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1          # macOS/Linux: source .venv/bin/activate
python -m pip install -r requirements.txt
python seed.py                      # demo users, lots and bids (deletes all existing rows)
python app.py
```

Open http://127.0.0.1:5000.

| Demo account | Password | Notes |
| --- | --- | --- |
| `admin@example.com` | `admin-demo` | Must turn on 2FA (any authenticator app) before the admin page opens |
| `user1@example.com` … `user4@example.com` | `user-demo` | Each starts with 250 000 ₸ of play money |

- To upgrade a database from an earlier version without losing data, run `python migrate.py` (it is also
  upgraded automatically on the first request).
- Debug mode is off; set `FLASK_DEBUG=1` only on your own computer.
- Without a mail server, password reset links are printed in the terminal where the site runs.

## How the auction works

1. **Deposit.** Before the first bid on a lot, a member pays an entry deposit of 10% of the start price
   from their wallet. Wallet top-ups are simulated (up to 1 000 000 ₸ at a time); there is no payment provider.
2. **Bids.** The first bid must be at least the start price, later bids at least the current price plus the
   bid step. The money held for a bidder always covers their bid, or their automatic maximum if they set one.
   Sellers cannot bid on their own lots.
3. **Automatic bids.** With a maximum, the site bids for the member one step above any rival, never above the
   maximum. When two maximums compete, the higher one wins; a tie goes to the earlier bid.
4. **Outbid.** When someone stops leading, their extra reserve is returned at once and only the entry deposit
   stays held. They get a notification.
5. **Soft close.** A bid in the last 30 seconds moves the closing time 2 minutes later.
6. **Buy now.** While no bid has reached the Buy now price, any member can buy the lot at that price and close it.
7. **Closing.** Lots close on the next page visit after their closing time (no background worker is needed).
   The highest bid wins if it meets the reserve price; the winning amount is paid to the seller, everyone else
   gets their deposit back. Below the reserve, the lot ends unsold and all money is returned.
8. **Hand-over.** The seller marks the item as sent, the buyer marks it as received, and then the buyer can
   rate the seller once (1–5 stars).

Every money movement is one row in `wallet_transactions`, and a balance can never go below zero.

## Search and filters

The home page (`/`) accepts these query parameters, which can be combined:

| Parameter | Values |
| --- | --- |
| `q` | Text in the title (`%` and `_` are matched literally) |
| `status` | `active` (default), `closed`, `unsold` or `all` |
| `category` | `electronics`, `home`, `fashion`, `collectibles`, `sports`, `books`, `kids`, `other` |
| `condition` | `new`, `like_new`, `good`, `used`, `for_parts` |
| `min_price`, `max_price` | Range of the current price |
| `timing` | `express` (under 24 h left), `standard` (24–72 h), `long_term` (more than 72 h) |
| `swaps` | `1` shows only lots that accept item swaps |
| `sort` | `ending`, `newest`, `price_asc`, `price_desc`, `popular` |
| `page` | Page number (12 lots per page) |

## Security

- **Two-factor authentication (TOTP)** on the Security page (`/account/security`): set up with a QR code,
  codes cannot be reused, ten single-use recovery codes (only hashes are stored), 2FA secrets encrypted in the
  database. Turning 2FA on or off needs the password and a code. Administrators must use 2FA.
- **Log-in limits:** 5 attempts per email from one IP in 15 minutes, 30 wrong passwords per email in an hour,
  30 wrong 2FA codes per email in an hour, 20 failures per IP in 15 minutes (then HTTP 429). Unknown emails are
  treated like real ones, so the site does not reveal which accounts exist. Browsers with an earlier successful
  log-in are not locked out by attacks from other places.
- **Sessions:** stored on the server, so logging out really ends a session; they end after 12 hours without
  activity or after 7 days. Users can see their sessions and log out all other devices. Changing or resetting
  the password, changing 2FA and blocking a user end the other sessions.
- **Password reset:** links work once for 30 minutes, at most 3 e-mails per address in 15 minutes, and the
  link is built from `SITE_URL`, never from the request's Host header.
- **Privacy:** other members see names or masked emails; full emails only for both sides of a finished deal
  and for administrators with 2FA. Registration answers the same way for new and existing emails.
- **Security log** of log-ins, failures, 2FA and password changes and admin actions.
- **Browser protection:** Content Security Policy with a nonce for inline scripts, `X-Frame-Options: DENY`,
  `nosniff`, `Referrer-Policy`, `HttpOnly` and `SameSite=Lax` cookies, no caching of account pages.
- **Also:** CSRF tokens on every form, parameterized SQL, template autoescaping, hashed passwords, photos
  checked by their content and stored under random names.

Secrets are never stored in the repository. Without environment variables the site creates `.secret_key`
and `.totp_key` once (both are git-ignored).

## Putting the site online

See [docs/DEPLOY_PYTHONANYWHERE.md](docs/DEPLOY_PYTHONANYWHERE.md) for a free PythonAnywhere setup. The server
needs these settings in its WSGI file:

| Setting | Purpose |
| --- | --- |
| `SECRET_KEY` | Signs session cookies |
| `TOTP_ENCRYPTION_KEY` | Encrypts 2FA secrets; keep a private copy |
| `SITE_URL` | The site's address, used in password reset links |
| `BEHIND_PROXY=1`, `SESSION_COOKIE_SECURE=1` | Real client IP and HTTPS-only cookies behind the host's proxy |
| `TRUSTED_HOSTS` (optional) | Refuse requests for other host names |
| `MAIL_SERVER`, `MAIL_USERNAME`, `MAIL_PASSWORD` (optional) | Send real reset e-mails over SMTP |

## Tests

```powershell
python -m pytest
```

142 automated tests cover accounts and roles, bidding and automatic bids, deposits and the wallet ledger,
soft close, swaps, notifications, filters, categories, currency, translations, the profile page,
two-factor authentication, log-in limits, sessions and password reset.

## Project structure

| Path | Contents |
| --- | --- |
| `app.py` | Flask routes, access checks, CSRF, security headers, pages |
| `auth.py` | Log-in limits, server-side sessions, security log |
| `twofactor.py` | TOTP, QR codes, encrypted secrets, recovery codes |
| `bidding.py` | Manual and automatic bids, reserve price, Buy now, closing lots |
| `wallet.py` | Top-ups, deposits, settlement, seller payouts, wallet history |
| `swaps.py` | Item swap offers |
| `social.py` | Favorites, seller ratings |
| `notifications.py` | In-app notifications |
| `media.py` | Categories, conditions, photo checks and storage |
| `mailer.py` | E-mail (SMTP, or printed to the console) |
| `i18n.py`, `translations/` | English, Russian and Kazakh texts |
| `currency.py`, `auction_categories.py` | Tenge formatting, time-left groups |
| `db.py`, `schema.sql`, `migrate.py`, `seed.py` | Database helpers, tables, upgrades, demo data |
| `wsgi.py` | Entry point for a WSGI host |
| `templates/`, `static/` | Pages, styles and the small `app.js` |
| `tests/` | pytest suite |
| `auction_queries.sql` | SQL triggers, indexes and report queries |
| `.env.example` | All settings the app reads from the environment |
| `docs/` | ER diagram and other diagrams, deployment guide, analysis documents, aim, objectives, competitors and SWOT |

The Python modules stay in the repository root instead of a `src/` folder, because Flask and the tests import
them by name (`from wallet import ...`); moving them would break the imports and the WSGI entry point.
Demo data is created by `seed.py` instead of a `seed/` folder.
