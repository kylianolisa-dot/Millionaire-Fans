"""Homepage content: stadium slides, competition logos, previous winners, and safe image uploads."""
import os
import re
import secrets
import time

from . import clubs, config, content, db

DEFAULT_SLIDES = [
    {"image_url": "/slides/bernabeu.jpg", "link": ""},
    {"image_url": "/slides/chelsea-stadium.jpg", "title": "Back your club", "subtitle": "When they win, you play for the pot.", "link": ""},
    {"image_url": "/slides/old-trafford.jpg", "title": "Fastest fan wins", "subtitle": "Football trivia. Real prizes.", "link": ""},
    {"image_url": "/slides/champions-league.jpg", "title": "", "subtitle": "", "link": ""},
]
# No logos here on purpose: league logos belong to the leagues. Upload ones you are licensed to use.
DEFAULT_LEAGUES = ["Premier League", "La Liga", "Champions League", "Serie A", "Bundesliga", "Ligue 1", "NPFL", "AFCON"]


class HomeError(Exception):
    status = 400

    def __init__(self, msg):
        super().__init__(msg)
        self.msg = msg


def clean_url(u, required=False):
    """Only our own /uploads or /slides files, or an https:// address. Blocks javascript:, data:, http:."""
    u = (u or "").strip()
    if not u:
        if required:
            raise HomeError("Add an image")
        return ""
    if len(u) > 500 or re.search(r'[\s"\'<>\\]', u):
        raise HomeError("That image address isn't valid")
    if not (u.startswith("/uploads/") or u.startswith("/slides/") or u.startswith("https://")) or ".." in u:
        raise HomeError("Image must be uploaded here or be an https:// link")
    return u


def clean_link(l):
    l = (l or "").strip()
    if not l:
        return ""
    if len(l) > 300 or re.search(r'[\s"\'<>\\]', l) or not (l.startswith("#/") or l.startswith("https://")):
        raise HomeError("Link must start with #/ (inside the site) or https://")
    return l


def text_field(v, lo, hi, label):
    v = (v or "").strip() if isinstance(v, str) else ""
    if not lo <= len(v) <= hi:
        raise HomeError(f"{label} must be {lo}-{hi} characters" if lo else f"{label} is too long (max {hi})")
    return v


def to_int(v, label, lo=0, hi=10 ** 12):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise HomeError(f"{label} must be a whole number")
    if not lo <= n <= hi:
        raise HomeError(f"{label} is out of range")
    return n


# ------------------------------------------------------------------ uploads
def sniff_image(data: bytes):
    """File type from the actual bytes (never trust the browser's label). SVG is refused: it can carry scripts."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def save_upload(data: bytes):
    if not data:
        raise HomeError("Empty file")
    if len(data) > config.MAX_UPLOAD_BYTES:
        raise HomeError("Image must be under 4 MB")
    ext = sniff_image(data)
    if not ext:
        raise HomeError("Use a PNG, JPG or WebP image")
    os.makedirs(config.UPLOAD_DIR, exist_ok=True)
    name = secrets.token_hex(12) + ext                      # random name: no path tricks, no overwrites
    with open(os.path.join(config.UPLOAD_DIR, name), "wb") as f:
        f.write(data)
    return "/uploads/" + name


# ------------------------------------------------------------------ admin writes
def save_slide(d, sid=None):
    row = (clean_url(d.get("image_url"), True), text_field(d.get("title", ""), 0, 80, "Title"),
           text_field(d.get("subtitle", ""), 0, 140, "Subtitle"), clean_link(d.get("link")),
           to_int(d.get("sort", 0), "Order", -1000, 1000), 0 if d.get("active") is False else 1)
    if sid is None:
        return db.run("INSERT INTO slides(image_url,title,subtitle,link,sort,active) VALUES(?,?,?,?,?,?)", row)
    db.run("UPDATE slides SET image_url=?, title=?, subtitle=?, link=?, sort=?, active=? WHERE id=?", row + (sid,))
    return sid


def save_league(d, lid=None):
    row = (text_field(d.get("name"), 2, 40, "Name"), clean_url(d.get("logo_url")),
           to_int(d.get("sort", 0), "Order", -1000, 1000), 0 if d.get("active") is False else 1)
    if lid is None:
        return db.run("INSERT INTO leagues(name,logo_url,sort,active) VALUES(?,?,?,?)", row)
    db.run("UPDATE leagues SET name=?, logo_url=?, sort=?, active=? WHERE id=?", row + (lid,))
    return lid


def save_winner(d, wid=None):
    if d.get("consent") is not True:
        raise HomeError("Confirm you have the winner's permission to show their name and photo")
    amount = to_int(d.get("amount_kobo"), "Amount", 1)
    row = (text_field(d.get("name"), 2, 60, "Name"), clean_url(d.get("photo_url")), text_field(d.get("team"), 2, 40, "Team supported"),
           amount, to_int(d.get("won_on"), "Date", 946684800, int(time.time()) + 86400),
           text_field(d.get("note", ""), 0, 100, "Note"), 1, 0 if d.get("active") is False else 1)
    email = str(d.get("fan_email") or "").strip().lower()
    uid = None
    if email:
        u = db.one("SELECT id FROM users WHERE email=?", (email,))
        if not u:
            raise HomeError("No fan account has that email")
        uid = u["id"]
    row += (uid, text_field(d.get("slogan", ""), 0, 60, "Slogan") or None)
    if wid is None:
        return db.run("INSERT INTO winners(name,photo_url,team,amount_kobo,won_on,note,consent,active,user_id,slogan,created_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?)", row + (int(time.time()),))
    db.run("UPDATE winners SET name=?, photo_url=?, team=?, amount_kobo=?, won_on=?, note=?, consent=?, active=?, user_id=?, slogan=? WHERE id=?",
           row + (wid,))
    return wid


# ------------------------------------------------------------------ public read
def public_home():
    c = content.get_all()
    slides = db.rows("SELECT image_url,title,subtitle,link FROM slides WHERE active=1 ORDER BY sort, id")
    if not db.one("SELECT 1 FROM slides"):                   # nothing configured yet: use the built-in artwork
        slides = [dict(s) for s in DEFAULT_SLIDES]
        slides[0]["title"], slides[0]["subtitle"] = c["hero_title"], c["tagline"]
        for s in slides:
            s.setdefault("subtitle", "")
    if db.one("SELECT 1 FROM leagues"):
        leagues = db.rows("SELECT name, logo_url FROM leagues WHERE active=1 ORDER BY sort, id")
    else:
        leagues = [{"name": n, "logo_url": ""} for n in DEFAULT_LEAGUES]
    winners = []
    for w in db.rows("SELECT w.name, w.photo_url, w.team, w.amount_kobo, w.won_on, w.note, w.slogan, u.club, u.badge_word, "
                     "u.slogan AS fan_slogan, u.badge_public FROM winners w LEFT JOIN users u ON u.id=w.user_id "
                     "WHERE w.active=1 AND w.consent=1 ORDER BY w.won_on DESC, w.id DESC LIMIT 12"):
        public = bool(w["badge_public"])            # a linked fan's badge and slogan show only if they allowed it
        winners.append({"name": w["name"], "photo_url": w["photo_url"], "team": w["team"], "amount_kobo": w["amount_kobo"],
                        "won_on": w["won_on"], "note": w["note"],
                        "badge": clubs.badge_text(w["badge_word"], w["club"]) if public else None,
                        "slogan": (w["fan_slogan"] if public and w["fan_slogan"] else w["slogan"])})
    return {"slides": slides, "leagues": leagues, "winners": winners}
