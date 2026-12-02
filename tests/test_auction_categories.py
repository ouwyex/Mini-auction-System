"""Boundaries and ordering of the time-based categories in auction_categories.py."""
from datetime import datetime, timedelta, timezone

from auction_categories import annotate_auction_categories, classify_auction

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def code(hours):
    return classify_auction((NOW + timedelta(hours=hours)).isoformat(), now=NOW)["code"]


def test_category_boundaries():
    assert code(1) == "express" and code(24) == "express"
    assert code(24.01) == "standard" and code(72) == "standard"
    assert code(72.01) == "long_term" and code(200) == "long_term"
    assert code(0) == "expired" and code(-5) == "expired"


def test_remaining_seconds_never_negative():
    assert classify_auction((NOW - timedelta(hours=1)).isoformat(), now=NOW)["remaining_seconds"] == 0


def test_lots_are_sorted_express_first_then_by_closing_time():
    lots = [{"id": 1, "closes_at": (NOW + timedelta(days=5)).isoformat()},
            {"id": 2, "closes_at": (NOW + timedelta(hours=48)).isoformat()},
            {"id": 3, "closes_at": (NOW + timedelta(hours=12)).isoformat()},
            {"id": 4, "closes_at": (NOW + timedelta(hours=2)).isoformat()}]
    ordered = annotate_auction_categories(lots, now=NOW)
    assert [lot["id"] for lot in ordered] == [4, 3, 2, 1]
    assert [lot["auction_category_label"] for lot in ordered] == ["Express", "Express", "Standard", "Long-term"]
