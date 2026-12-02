"""Lot categories and photo uploads.

Photos are checked by their first bytes (not by the file name), limited to MAX_PHOTO_BYTES,
saved under a random name inside UPLOAD_DIR and removed when the lot no longer needs them.
"""
from pathlib import Path
import secrets

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
MAX_PHOTO_BYTES = 3 * 1024 * 1024

# Fixed list so filters and badges stay predictable. "other" is the default for old lots.
CATEGORIES = {
    "electronics": "Electronics",
    "home": "Home & garden",
    "fashion": "Fashion",
    "collectibles": "Collectibles & art",
    "sports": "Sports & outdoors",
    "books": "Books, music & games",
    "kids": "Kids & toys",
    "other": "Other",
}

# (magic bytes check, extension)
_SIGNATURES = (
    (lambda head: head.startswith(b"\xff\xd8\xff"), ".jpg"),
    (lambda head: head.startswith(b"\x89PNG\r\n\x1a\n"), ".png"),
    (lambda head: head[:6] in (b"GIF87a", b"GIF89a"), ".gif"),
    (lambda head: head[:4] == b"RIFF" and head[8:12] == b"WEBP", ".webp"),
)


def category_label(code):
    return CATEGORIES.get(code, CATEGORIES["other"])


def parse_category(value):
    """Return a valid category code or raise ValueError with a readable message."""
    value = (value or "other").strip().lower()
    if value not in CATEGORIES:
        raise ValueError("Choose one of the listed categories.")
    return value


def read_photo(file_storage):
    """Validate an uploaded photo. Returns (bytes, extension) or None when no file was chosen."""
    if file_storage is None or not file_storage.filename:
        return None
    data = file_storage.read(MAX_PHOTO_BYTES + 1)
    if not data:
        return None
    if len(data) > MAX_PHOTO_BYTES:
        raise ValueError("The photo must be 3 MB or smaller.")
    for matches, extension in _SIGNATURES:
        if matches(data[:16]):
            return data, extension
    raise ValueError("The photo must be a JPEG, PNG, GIF or WebP image.")


def save_photo(photo, upload_dir=None):
    """Write validated photo bytes under a random name and return that name."""
    folder = Path(upload_dir or UPLOAD_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    data, extension = photo
    name = secrets.token_hex(16) + extension
    (folder / name).write_bytes(data)
    return name


def safe_name(name):
    """True only for names this module creates (no folders, no dots except the extension)."""
    if not name or "/" in name or "\\" in name:
        return False
    stem, dot, extension = name.partition(".")
    return len(stem) == 32 and all(c in "0123456789abcdef" for c in stem) and dot and \
        "." + extension in {ext for _, ext in _SIGNATURES}


def delete_photo(name, upload_dir=None):
    """Remove a stored photo; missing files and foreign names are ignored."""
    if safe_name(name):
        (Path(upload_dir or UPLOAD_DIR) / name).unlink(missing_ok=True)


MAX_PHOTOS = 5

CONDITIONS = {
    "new": "New",
    "like_new": "Like new",
    "good": "Good",
    "used": "Used",
    "for_parts": "For parts or repair",
}


def condition_label(code):
    return CONDITIONS.get(code, CONDITIONS["used"])


def read_photos(files):
    """Validate several uploads. Returns a list of (bytes, extension); raises ValueError on a bad file."""
    photos = []
    for file_storage in files:
        photo = read_photo(file_storage)
        if photo:
            photos.append(photo)
    if len(photos) > MAX_PHOTOS:
        raise ValueError(f"You can add up to {MAX_PHOTOS} photos.")
    return photos


def lot_photos(database, lot_id):
    return database.execute("SELECT id, name, position FROM lot_photos WHERE lot_id = ? ORDER BY position, id",
                            (lot_id,)).fetchall()


def add_lot_photos(database, lot_id, photos, upload_dir=None):
    """Save photos after the existing ones (up to MAX_PHOTOS) and refresh the cover. Returns saved names."""
    existing = lot_photos(database, lot_id)
    if len(existing) + len(photos) > MAX_PHOTOS:
        raise ValueError(f"A lot can have up to {MAX_PHOTOS} photos. Remove some before adding more.")
    names = []
    position = (existing[-1]["position"] + 1) if existing else 0
    for photo in photos:
        name = save_photo(photo, upload_dir)
        database.execute("INSERT INTO lot_photos (lot_id, name, position) VALUES (?, ?, ?)", (lot_id, name, position))
        names.append(name)
        position += 1
    sync_cover(database, lot_id)
    return names


def remove_lot_photos(database, lot_id, photo_ids=None, upload_dir=None):
    """Delete some (or all, when photo_ids is None) photos of a lot from disk and the database."""
    for row in lot_photos(database, lot_id):
        if photo_ids is None or row["id"] in photo_ids:
            delete_photo(row["name"], upload_dir)
            database.execute("DELETE FROM lot_photos WHERE id = ?", (row["id"],))
    sync_cover(database, lot_id)


def sync_cover(database, lot_id):
    """lots.photo always holds the first photo, so lists and cards need no extra query."""
    first = database.execute("SELECT name FROM lot_photos WHERE lot_id = ? ORDER BY position, id LIMIT 1",
                             (lot_id,)).fetchone()
    database.execute("UPDATE lots SET photo = ? WHERE id = ?", (first["name"] if first else None, lot_id))
