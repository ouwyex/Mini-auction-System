# AI usage

This file lists honestly where AI tools were used in the Mini Auction System and what the team checked.
It matches section 7 of the group report and section 5 of each individual report.

## Rules we followed

- Every AI change was run with `python -m pytest` before it was kept.
- No real passwords, keys or personal data were given to the AI; demo accounts only.
- We must be able to explain every part of the code we submit.

**AI tool used by the whole team:** Claude (Anthropic), in chat sessions.

---

## Work done together (December)

These parts were made in shared chat sessions with Claude while the team worked together. The final files
were then split by role, and each member uploaded their part, so on GitHub they appear in several members'
commits.

### 1. Redesign of every page (light and dark theme, phone layout, profile page)

- **What the AI produced:** `static/style.css`, `static/app.js` and the templates in `templates/`.
- **What We checked or changed:** We listed the functions that must keep working and confirmed the list
  before any change. The full test suite was run after each step, and every page was opened in a browser
  and checked on screenshots.

### 2. Photos and categories, favorites, ratings, seller page, payouts, My sales, admin statistics

- **What the AI produced:** `media.py`, `social.py`, changes in `app.py`, `wallet.py`, `schema.sql` and
  `db.py`, and new tests.
- **What We checked or changed:** We chose which features to add. The tests check money (every balance equals
  the sum of its history) and permissions.

### 3. Automatic bidding, reserve price, Buy now, gallery, questions, hand-over, reports, log-in limit, password reset

- **What the AI produced:** `bidding.py`, `mailer.py`, routes, templates and `tests/test_auction_features.py`.
- **What We checked or changed:** there is a test for each rule, for example two automatic maximums, equal
  maximums, reserve not met and Buy now paying the seller. A test found a wrong tie rule in automatic
  bidding, and it was fixed.

### 4. Old tests that failed on `master`

- **What the AI produced:** updated expectations for the full-reserve rule (the tests were written for the
  10% deposit rule).
- **What We checked or changed:** We checked that the code was right and the tests were outdated, and kept the
  meaning of each test. One test was changed on purpose because winner emails are now hidden.

### 5. Three interface languages (English, Russian, Kazakh)

- **What the AI produced:** `i18n.py`, `translations/ru.json`, `translations/kk.json`, `tests/test_i18n.py`.
- **What We checked or changed:** We chose the three languages. A script opened every page in Russian and Kazakh
  and listed any English left. A bug where logging in reset the language was found and fixed.

### 6. The team's original look on every page

- **What the AI produced:** changes in `static/style.css` and `templates/home.html`, and the Russian and
  Kazakh texts for the home banner.
- **What We checked or changed:** We compared three design options on screenshots and chose to keep every
  function and bring back the original green and orange look. Every page was checked again in both themes and
  three languages.

### 7. Tenge prices, Kazakh wording, hosting preparation

- **What the AI produced:** `currency.py`, `wsgi.py`, an SMTP option in `mailer.py`,
  `docs/DEPLOY_PYTHONANYWHERE.md`, tenge prices in `seed.py`, and about 90 rewritten Kazakh texts (for
  example "ставка" became "баға ұсынысы", and "Ұтылған" (lost) was corrected to "Жеңген" (won)).
- **What We checked or changed:** We asked for one currency, Kazakh fixes and free hosting. Tests that contain
  amounts were updated to the new format with the same meaning, and a test for the format was added. The
  hosting guide follows the PythonAnywhere help pages.

### 8. Documentation

- **What the AI produced:** `docs/ER_DIAGRAM.md`, the diagrams in `docs/diagrams/`,
  README sections and this file.
- **What We checked or changed:** the facts in the documents were compared with the code and the tests.

---

## Ashirbekov Adiz (ouwyex)

- **Project foundation:** the AI gave a first version of the Flask app, the schema, the pages and the tests from
  my description of the requirements. I ran the app and the tests, checked every rule of the bid route against
  the requirements and fixed the order of the checks.
- **Analysis documents and acceptance tests:** the AI helped with the structure of the analysis documents and
  drafts of the acceptance tests. I compared each test with the real behaviour of the site, kept only tests
  tied to a requirement and wrote the conclusions myself.

## Urazakov Omar (xlebur)

- **Two-factor authentication and account security:** the AI gave code and tests for TOTP, recovery codes,
  server-side sessions, log-in limits and the security log. I reviewed every part as an attacker would (code
  reuse, many IPs, forged Host header), asked for fixes and merged only when all tests passed (pull request #5).

## Mukhtarova Sarbinaz (fiswmsi)

- **QA requirement tests and the final test suite:** the AI gave drafts of the tests for each requirement and
  helped combine the tests with the 2FA changes. I checked that each test fails when its rule is broken, ran the
  full suite with `python -m pytest` and fixed the tests that passed for the wrong reason (pull request #6).

## Kengessov Miras (Kenesov-Miras)

- **November features (deposit, wallet history, filter, notifications, soft close, item swaps):** the AI gave
  code and tests for each feature, built step by step on separate branches (pull requests #1–#4). I decided the
  rules: one deposit per user and lot, not per bid (`UNIQUE (lot_id, user_id)`), and item swaps built inside the
  auction, following the teacher's idea. Each pull request was merged only after all tests passed.
- **Final database part (schema, migrations, seed data, ER diagram):** the AI gave drafts of the migrations, the
  seed script and the ER diagram. I checked that an old database upgrades without losing data and that the seed
  works on old SQLite (numbers passed as parameters).

## Sharipkazy Dariya (SDariya)

- **SQL queries (`auction_queries.sql`):** the AI gave drafts of the trigger, indexes and queries. I ran each
  query, rewrote the file for SQLite and our real columns, fixed the 30-second trigger condition and wrote the
  tie rule for winners.
- **Notifications and time categories modules:** the AI gave drafts of the two modules and their integration
  guides. I checked the time boundaries (24 hours, 3 days) and that the modules fit the existing `app.py` and
  database.
