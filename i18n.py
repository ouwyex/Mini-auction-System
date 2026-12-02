"""Interface in three languages: English (source), Russian and Kazakh.

Texts are written in English in the code and templates. translations/ru.json and translations/kk.json
map each English text to its translation. Two ways to translate:

- gettext(text, **values): for fixed texts in templates, e.g. _("{n} bids", n=3).
- translate_message(text): for messages that were built in English at run time (flash messages,
  notifications saved in the database). Keys may contain "{}" for a changing part, so
  "Bid must be at least {}." also translates "Bid must be at least 14.00.".

A missing translation falls back to English, so a page never breaks.
"""
import json
from pathlib import Path
import re

LANGUAGES = {"en": "English", "ru": "Русский", "kk": "Қазақша"}
DEFAULT = "en"
FOLDER = Path(__file__).resolve().parent / "translations"

_catalogs = {}
_patterns = {}


def _load(lang):
    if lang not in _catalogs:
        path = FOLDER / f"{lang}.json"
        catalog = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        _catalogs[lang] = catalog
        patterns = []
        for key, value in catalog.items():
            if "{}" in key:
                parts = [re.escape(part) for part in key.split("{}")]
                patterns.append((re.compile("^" + "(.+?)".join(parts) + "$", re.S), value))
        # Longer keys first, so the most specific pattern wins.
        patterns.sort(key=lambda item: -len(item[0].pattern))
        _patterns[lang] = patterns
    return _catalogs[lang]


def gettext(lang, text, **values):
    translated = text if lang == DEFAULT else _load(lang).get(text, text)
    if values:
        try:
            return translated.format(**values)
        except (KeyError, IndexError, ValueError):
            return text.format(**values)
    return translated


def translate_message(lang, text):
    """Translate a finished English sentence, including ones with numbers or titles inside."""
    if lang == DEFAULT or not text:
        return text
    catalog = _load(lang)
    if text in catalog:
        return catalog[text]
    for pattern, value in _patterns[lang]:
        match = pattern.match(text)
        if match:
            # A part that is itself a known text (for example a reason like "Lot closed" or a whole
            # sentence) is translated too; titles and numbers stay as they are.
            parts = [catalog.get(group) or (translate_message(lang, group) if group.endswith(".") else group)
                     for group in match.groups()]
            try:
                return value.format(*parts)
            except (IndexError, ValueError):
                return text
    return text


def best_match(accept_languages):
    """Pick a supported language from the browser's Accept-Language header."""
    best = accept_languages.best_match(list(LANGUAGES)) if accept_languages else None
    return best or DEFAULT


def reload():
    _catalogs.clear()
    _patterns.clear()
