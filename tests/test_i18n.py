"""English, Russian and Kazakh interface."""
import json
from pathlib import Path
import re

import i18n
from test_deposits import add_lot, add_user, client, db, login_as, post  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


def test_both_catalogs_have_the_same_texts_and_placeholders():
    ru = json.loads((ROOT / "translations" / "ru.json").read_text(encoding="utf-8"))
    kk = json.loads((ROOT / "translations" / "kk.json").read_text(encoding="utf-8"))
    assert ru.keys() == kk.keys() and len(ru) > 500
    for catalog in (ru, kk):
        for english, translated in catalog.items():
            assert sorted(re.findall(r"\{\w*\}", english)) == sorted(re.findall(r"\{\w*\}", translated)), english


def test_language_switcher_changes_the_interface(client):
    assert b"Apply" in client.get("/").data and b'lang="en"' in client.get("/").data
    client.get("/lang/ru")
    page = client.get("/").get_data(as_text=True)
    assert 'lang="ru"' in page and "Применить" in page and "Все категории" in page
    client.get("/lang/kk")
    assert "Қолдану" in client.get("/").get_data(as_text=True)
    client.get("/lang/xx")   # unknown codes are ignored
    assert "Қолдану" in client.get("/").get_data(as_text=True)


def test_browser_language_is_used_until_the_user_chooses(client):
    assert "Применить" in client.get("/", headers={"Accept-Language": "ru-RU,ru;q=0.9"}).get_data(as_text=True)
    client.get("/lang/en")
    assert "Apply" in client.get("/", headers={"Accept-Language": "ru-RU,ru;q=0.9"}).get_data(as_text=True)


def test_messages_with_numbers_and_titles_are_translated(client):
    seller = add_user("seller@example.com")
    lot = add_lot(seller, start_price=100, title="Clock")
    buyer = add_user("buyer@example.com", balance=500)
    login_as(client, buyer)
    client.get("/lang/ru")
    post(client, f"/lots/{lot}/deposit")
    page = post(client, f"/lots/{lot}/bid", {"amount": "50"}, follow_redirects=True).get_data(as_text=True)
    assert "Ставка должна быть не меньше 100\u00a0₸." in page
    assert i18n.translate_message("kk", "You have been outbid on 'Clock'. The current bid is 12.00.") == \
        "«Clock» лотында сізден жоғары баға ұсынылды. Қазіргі баға: 12.00."
    assert i18n.translate_message("ru", "Lot cancelled: \"Clock\"") == "Лот отменён: «Clock»"
    assert i18n.translate_message("ru", "Some text nobody translated.") == "Some text nobody translated."


def test_language_survives_logging_in(client):
    add_user("me@example.com")
    client.get("/lang/kk")
    post(client, "/login", {"email": "me@example.com", "password": "password-123"})
    assert "Шығу" in client.get("/").get_data(as_text=True)   # "Log out" in Kazakh
