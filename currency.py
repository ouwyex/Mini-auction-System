"""How amounts of money are shown to people. The site works in Kazakhstani tenge (₸)."""

CURRENCY = "₸"


def money(value):
    """An amount in tenge as people write it in Kazakhstan: 27 500 ₸, or 1 250.50 ₸ when there are tiyn.

    Non-breaking spaces keep the number and the sign on one line."""
    value = round(float(value or 0), 2)
    text = f"{abs(value):,.0f}" if value == int(value) else f"{abs(value):,.2f}"
    return ("-" if value < 0 else "") + text.replace(",", "\u00a0") + "\u00a0" + CURRENCY
