"""Club badge options and validation."""
import re

CLUBS = [
    "Arsenal", "Aston Villa", "Brighton", "Chelsea", "Crystal Palace", "Everton", "Fulham", "Liverpool", "Manchester City",
    "Manchester United", "Newcastle United", "Tottenham Hotspur", "West Ham United", "Wolves",
    "Real Madrid", "Barcelona", "Atlético Madrid", "Sevilla", "Valencia", "Athletic Bilbao",
    "Juventus", "AC Milan", "Inter Milan", "Napoli", "AS Roma", "Lazio",
    "Bayern Munich", "Borussia Dortmund", "RB Leipzig", "Bayer Leverkusen",
    "Paris Saint-Germain", "Marseille", "Lyon", "Monaco",
    "Ajax", "Benfica", "Porto", "Sporting CP", "Celtic", "Rangers",
    "Al Ahly", "Zamalek", "Enyimba", "Rangers International", "Remo Stars", "Kano Pillars", "Mamelodi Sundowns", "Kaizer Chiefs", "Orlando Pirates", "TP Mazembe",
]
OTHER = "Other"
BADGE_WORDS = ["Die-hard", "Loyal", "Born and bred", "Proud"]
SLOGAN_MAX = 60
_BAD = re.compile(r"[\x00-\x1f\x7f<>]")


class BadgeError(Exception):
    pass


def clean_text(v, lo, hi, label):
    v = " ".join(str(v or "").split())
    if _BAD.search(v) or not lo <= len(v) <= hi:
        raise BadgeError(f"{label} must be {lo}-{hi} characters, with no < or > symbols" if lo else f"{label} can be up to {hi} characters, with no < or > symbols")
    return v


def validate(d):
    """Returns (club|None, badge_word|None, slogan|None)."""
    club = str(d.get("club") or "").strip()
    if not club:
        return None, None, clean_text(d.get("slogan", ""), 0, SLOGAN_MAX, "Slogan") or None
    if club == OTHER:
        club = clean_text(d.get("other_club"), 2, 40, "Club name")
    elif club not in CLUBS:
        raise BadgeError("Choose a club from the list, or choose Other")
    word = str(d.get("badge_word") or BADGE_WORDS[0])
    if word not in BADGE_WORDS:
        raise BadgeError("Choose one of the badge messages")
    return club, word, clean_text(d.get("slogan", ""), 0, SLOGAN_MAX, "Slogan") or None


def badge_text(word, club):
    return f"{word} {club} fan" if word and club else None
