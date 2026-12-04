# Project documents

Team 9, Mini Auction System. The same text is in section 2 of the group report.

## Aim

Build a web auction where members list items and sell them to the highest bidder, with the winner's money
held in advance so every sale is paid.

## Objectives

1. A visitor can register, log in, reset a forgotten password and list a lot with up to 5 photos, a category,
   a condition, a start price, a bid step, a closing time and an optional reserve and Buy now price.
2. A member can bid manually or set an automatic maximum; a 10% entry deposit and a full reserve of the bid
   guarantee payment, and a bid in the last 30 seconds extends the auction by 2 minutes.
3. When a lot closes, the seller is paid automatically, losers get their deposits back, the buyer confirms the
   hand-over and can rate the seller once.
4. Lots can be searched, filtered (status, category, condition, price, time left, swaps) and sorted; the
   interface works in English, Russian and Kazakh, in a light and a dark theme and on phones; prices are in
   tenge (₸).
5. An administrator can block users, review reports, delete lots and see statistics, including a check that
   every wallet balance equals its transaction history; at least 90 automated tests pass, and the site can run
   online on a free host.

## Competitor analysis

| Competitor | What they do well | Weak points | How we are different |
| --- | --- | --- | --- |
| eBay | Huge audience; automatic (proxy) bidding up to the buyer's maximum; Buy It Now; seller ratings. | Fees for sellers and buyers, foreign currency and shipping; no local hand-over; not localized for Kazakhstan. | Same proven ideas (automatic bidding, Buy now, ratings) for local hand-overs, in English, Russian and Kazakh, with no fees in the demo. |
| OLX.kz | The largest classifieds service in Kazakhstan; free listings; many categories; safety rules and reporting of suspicious ads. | Fixed price or haggling in chat, no auction; a buyer can agree and disappear; phishing look-alike sites are a known problem. | Real auctions with a timer; money is held before bidding, so the winner always pays; reports go to an admin dashboard. |
| Catawiki | Curated weekly auctions checked by experts; Buy now on some objects; buyer protection holds money until delivery. | Buyer Protection fee of 9% + €3 per order; only special objects; aimed at Europe. | Open to everyday items; no fees; item swaps as an extra way to pay; hand-over steps instead of shipping. |

## SWOT

| Strengths | Weaknesses |
| --- | --- |
| Payment is guaranteed: deposit plus full reserve of every bid | Play money only, no payment provider |
| Automatic bidding, reserve price, Buy now, item swaps | Lots close on the next page visit, not by a scheduler |
| Three interface languages, dark theme, phone layout | No mail server by default: reset links go to the log |
| Two-factor log-in, 137 automated tests, ledger check | SQLite and local photo storage suit one server only |

| Opportunities | Threats |
| --- | --- |
| Connect a local payment provider for real deposits | Large existing platforms (OLX.kz, Kaspi announcements) |
| Campus and city auctions for students | Fraud and fake lots need moderation |
| Mobile app on top of the same server | Legal rules for handling real money |

## Other documents

- Use-case diagram: [diagrams/use_case.png](diagrams/use_case.png)
- ER diagram: [diagrams/er_diagram.png](diagrams/er_diagram.png), text version [ER_DIAGRAM.md](ER_DIAGRAM.md)
- Analysis: [analysis/](analysis/)
- Hosting guide: [DEPLOY_PYTHONANYWHERE.md](DEPLOY_PYTHONANYWHERE.md)
