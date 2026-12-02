"""Draw the use-case, ER and architecture diagrams as SVG files.

Run: python docs/diagrams/make_diagrams.py  (the PNG copies were exported from these SVGs in a browser).
"""
from pathlib import Path
from xml.sax.saxutils import escape as esc
OUT = Path(__file__).resolve().parent   # writes the .svg files next to this script
FONT = "font-family='Segoe UI, Helvetica, Arial, sans-serif'"
INK, MUTED, LINE, ACC, SOFT = "#1d2433", "#5b6475", "#c7ccd6", "#3653f0", "#eef1ff"

def svg(w, h, body, title):
    return (f"<svg xmlns='http://www.w3.org/2000/svg' width='{w}' height='{h}' viewBox='0 0 {w} {h}' {FONT}>"
            f"<title>{esc(title)}</title><rect width='100%' height='100%' fill='#ffffff'/>{body}</svg>")

def text(x, y, s, size=14, weight=400, fill=INK, anchor="middle"):
    return f"<text x='{x}' y='{y}' font-size='{size}' font-weight='{weight}' fill='{fill}' text-anchor='{anchor}'>{esc(s)}</text>"

# ---------------- use case
def actor(x, y, label):
    return (f"<g stroke='{INK}' stroke-width='2' fill='none'><circle cx='{x}' cy='{y}' r='13'/>"
            f"<line x1='{x}' y1='{y+13}' x2='{x}' y2='{y+52}'/><line x1='{x-24}' y1='{y+28}' x2='{x+24}' y2='{y+28}'/>"
            f"<line x1='{x}' y1='{y+52}' x2='{x-20}' y2='{y+82}'/><line x1='{x}' y1='{y+52}' x2='{x+20}' y2='{y+82}'/></g>"
            + text(x, y + 104, label, 15, 700))

def usecase(cx, cy, label, rx=150):
    return (f"<ellipse cx='{cx}' cy='{cy}' rx='{rx}' ry='24' fill='{SOFT}' stroke='{ACC}' stroke-width='1.5'/>"
            + text(cx, cy + 5, label, 13.5))

W, H = 1400, 1040
cases_left = [  # (label, y) shared by guest/member
    ("Browse, search and filter lots", 140), ("Register / log in / reset password", 200), ("Switch language and theme", 260),
]
member = [("Pay deposit and place a bid", 340), ("Set an automatic maximum bid", 400), ("Buy now", 460),
          ("Ask the seller a question", 520), ("Save lots to favorites", 580), ("Create and edit a lot with photos", 640),
          ("Offer or accept an item swap", 700), ("Confirm hand-over and rate the seller", 760),
          ("Top up wallet and view history", 820), ("Report a lot", 880)]
admin = [("Block or unblock members", 330), ("Review reports", 400), ("Delete a lot (refunds money)", 470),
         ("View marketplace statistics", 540)]
system = [("Close expired lots and pay sellers", 720), ("Send ending-soon reminders", 790), ("Return deposits of losers", 860)]
body = [f"<rect x='300' y='60' width='860' height='940' rx='18' fill='none' stroke='{LINE}' stroke-width='2'/>",
        text(730, 92, "Mini Auction System", 18, 700, ACC)]
cx1, cx2 = 560, 930
guest = (110, 150); mem = (110, 520); adm = (1290, 380); sysa = (1290, 740)
def link(ax, ay, bx, by): return f"<line x1='{ax}' y1='{ay}' x2='{bx}' y2='{by}' stroke='{MUTED}' stroke-width='1.2'/>"
for _, y in cases_left:
    body.append(link(guest[0] + 30, guest[1] + 30, cx1 - 190, y)); body.append(link(mem[0] + 30, mem[1] + 30, cx1 - 190, y))
for _, y in member: body.append(link(mem[0] + 30, mem[1] + 30, cx1 - 190, y))
for _, y in admin: body.append(link(adm[0] - 30, adm[1] + 30, cx2 + 170, y))
for _, y in system: body.append(link(sysa[0] - 30, sysa[1] + 30, cx2 + 170, y))
body.append(link(adm[0] - 30, adm[1] + 30, cx1 + 190, 200))   # admin logs in too
for label, y in cases_left: body.append(usecase(cx1, y, label, 190))
for label, y in member: body.append(usecase(cx1, y, label, 190))
for label, y in admin: body.append(usecase(cx2, y, label, 170))
for label, y in system: body.append(usecase(cx2, y, label, 170))
body += [actor(*guest, "Guest"), actor(*mem, "Member (buyer / seller)"), actor(*adm, "Administrator"),
         actor(*sysa, "System (on each request)")]
body.append(text(700, 1028, "Use-case diagram: 4 actors, 20 use cases", 12, 400, MUTED))
(OUT / "use_case.svg").write_text(svg(W, H, "".join(body), "Use-case diagram"), encoding="utf-8")

# ---------------- ER
entities = {
 "users": (40, 60, ["PK id", "email (unique)", "password_hash", "role", "is_blocked", "balance ≥ 0", "first_name, last_name"]),
 "lots": (470, 60, ["PK id", "FK seller_id → users", "title, description", "start_price, bid_step", "current_price, closes_at",
                    "status", "category, item_condition", "reserve_price, buy_now_price", "deal_status, views"]),
 "bids": (900, 60, ["PK id", "FK lot_id → lots", "FK bidder_id → users", "amount", "created_at"]),
 "auto_bids": (900, 300, ["PK/FK lot_id → lots", "PK/FK user_id → users", "max_amount", "active"]),
 "deposits": (470, 420, ["PK id", "FK lot_id → lots", "FK user_id → users", "amount (held funds)", "status", "UNIQUE (lot_id, user_id)"]),
 "wallet_transactions": (40, 420, ["PK id", "FK user_id → users", "kind", "amount, balance_after", "lot_id", "description"]),
 "swap_offers": (900, 520, ["PK id", "FK lot_id → lots", "FK offerer_id → users", "item_title, estimated_value", "status"]),
 "seller_ratings": (470, 700, ["PK id", "FK lot_id → lots (unique)", "FK rater_id → users", "FK seller_id → users", "stars 1–5, comment"]),
 "favorites": (40, 720, ["PK/FK user_id → users", "PK/FK lot_id → lots", "created_at"]),
 "lot_questions": (900, 760, ["PK id", "FK lot_id → lots", "FK asker_id → users", "question, answer"]),
}
BW, RH = 330, 24
body, boxes = [], {}
for name, (x, y, rows) in entities.items():
    h = 40 + RH * len(rows) + 8
    boxes[name] = (x, y, BW, h)
    body.append(f"<rect x='{x}' y='{y}' width='{BW}' height='{h}' rx='10' fill='#fff' stroke='{ACC}' stroke-width='1.5'/>")
    body.append(f"<path d='M{x} {y+10} a10 10 0 0 1 10 -10 h{BW-20} a10 10 0 0 1 10 10 v28 h-{BW} z' fill='{ACC}'/>")
    body.append(text(x + BW / 2, y + 26, name, 15, 700, "#fff"))
    for i, row in enumerate(rows):
        key = row.startswith(("PK", "FK"))
        body.append(text(x + 14, y + 60 + RH * i, row, 13, 600 if key else 400, ACC if key else INK, "start"))
def mid(name, side):
    x, y, w, h = boxes[name]
    return {"l": (x, y + h / 2), "r": (x + w, y + h / 2), "t": (x + w / 2, y), "b": (x + w / 2, y + h)}[side]
entities_order = None
def edge(name, side, frac=0.5):
    x, y, w, h = boxes[name]
    return {"l": (x, y + h * frac), "r": (x + w, y + h * frac), "t": (x + w * frac, y), "b": (x + w * frac, y + h)}[side]
def curve(a, b, label):
    (x1, y1), (x2, y2) = a, b
    body.insert(0, f"<path d='M{x1} {y1} C{(x1+x2)/2} {y1}, {(x1+x2)/2} {y2}, {x2} {y2}' fill='none' stroke='{MUTED}' stroke-width='1.4'/>")
    body.append(text(x2 - 8, y2 - 8, label, 12, 600, MUTED, "end"))
def poly(points, label, lx, ly, anchor="start"):
    d = "M" + " L".join(f"{x} {y}" for x, y in points)
    body.insert(0, f"<path d='{d}' fill='none' stroke='{MUTED}' stroke-width='1.4'/>")
    body.append(text(lx, ly, label, 12, 600, MUTED, anchor))
# users -> lots, users -> wallet (straight down), users -> favorites (left gutter)
curve(edge("users", "r", .35), edge("lots", "l", .2), "1 : N sells")
ux, uy, uw, uh = boxes["users"]; wx, wy, ww, wh = boxes["wallet_transactions"]; fx, fy, fw, fh = boxes["favorites"]
poly([(ux + uw / 2, uy + uh), (wx + ww / 2, wy)], "1 : N", ux + uw / 2 + 8, (uy + uh + wy) / 2)
poly([(ux, uy + uh * .8), (ux - 22, uy + uh * .8), (fx - 22, fy + fh / 2), (fx, fy + fh / 2)], "1 : N", ux - 18, fy - 10)
# lots -> right column
for target, frac in (("bids", .45), ("auto_bids", .55), ("swap_offers", .65), ("lot_questions", .75)):
    curve(edge("lots", "r", frac), edge(target, "l", .3), "1 : N")
# lots -> deposits (down), lots -> seller_ratings (via the left gap)
lx, ly, lw, lh = boxes["lots"]; dx, dy, dw, dh = boxes["deposits"]; sx, sy, sw, sh = boxes["seller_ratings"]
poly([(lx + lw / 2, ly + lh), (dx + dw / 2, dy)], "1 : N", lx + lw / 2 + 8, (ly + lh + dy) / 2)
poly([(lx, ly + lh * .85), (lx - 40, ly + lh * .85), (sx - 40, sy + 24), (sx, sy + 24)], "1 : 0..1", sx - 46, sy + 14, "end")
body.append(text(660, 1000, "Main tables. Also in the database: notifications, lot_photos, lot_reports, lot_reminders, login_attempts, password_resets.", 12, 400, MUTED))
(OUT / "er_diagram.svg").write_text(svg(1270, 1020, "".join(body), "ER diagram"), encoding="utf-8")

# ---------------- architecture
def box(x, y, w, h, title, lines, fill="#fff", stroke=ACC):
    out = [f"<rect x='{x}' y='{y}' width='{w}' height='{h}' rx='14' fill='{fill}' stroke='{stroke}' stroke-width='1.8'/>",
           text(x + w / 2, y + 30, title, 17, 700, stroke)]
    for i, line in enumerate(lines):
        out.append(text(x + w / 2, y + 60 + 22 * i, line, 13.5, 400, INK))
    return "".join(out)
def arrow(x1, y1, x2, y2, label):
    return (f"<line x1='{x1}' y1='{y1}' x2='{x2}' y2='{y2}' stroke='{INK}' stroke-width='1.8' marker-end='url(#a)' marker-start='url(#a)'/>"
            + text((x1 + x2) / 2, (y1 + y2) / 2 - 10, label, 12.5, 600, MUTED))
body = ["<defs><marker id='a' viewBox='0 0 10 10' refX='5' refY='5' markerWidth='7' markerHeight='7' orient='auto-start-reverse'>"
        f"<path d='M0 0 L10 5 L0 10 z' fill='{INK}'/></marker></defs>",
        box(30, 90, 300, 300, "Browser", ["Jinja-rendered HTML pages", "style.css: light and dark theme", "app.js: countdown, live price,",
                                          "gallery, confirm dialogs", "Language: EN / RU / KK", "Phone layout with tab bar"]),
        box(450, 40, 420, 420, "Flask application (Python)", ["app.py: routes, forms, CSRF, sessions", "bidding.py: bids, auto-bid, reserve, buy now",
                                                             "wallet.py: deposits, reserves, payouts", "swaps.py: item swap offers",
                                                             "social.py: favorites, ratings", "media.py: photos, categories",
                                                             "notifications.py, mailer.py", "i18n.py + translations/*.json",
                                                             "auction_categories.py: time categories", "On each request: close expired lots,",
                                                             "send ending-soon reminders"], SOFT),
        box(990, 60, 280, 200, "SQLite database", ["auction.db", "16 tables (schema.sql)", "db.py upgrades old databases", "BEGIN IMMEDIATE for bids"]),
        box(990, 300, 280, 140, "uploads/ folder", ["Lot photos (random names)", "checked by first bytes"]),
        box(450, 500, 420, 100, "Terminal (demo mail)", ["Password reset links are printed here"], "#fff", MUTED),
        arrow(330, 240, 450, 240, "HTTP: GET / POST"), arrow(870, 160, 990, 160, "SQL (sqlite3)"),
        arrow(870, 370, 990, 370, "files"), f"<line x1='660' y1='460' x2='660' y2='500' stroke='{MUTED}' stroke-width='1.8' stroke-dasharray='5 4'/>",
        text(650, 640, "Architecture: server-rendered Flask app with a SQLite database; no separate frontend build.", 12.5, 400, MUTED)]
(OUT / "architecture.svg").write_text(svg(1300, 660, "".join(body), "Architecture"), encoding="utf-8")
print("Wrote use_case.svg, er_diagram.svg and architecture.svg")
