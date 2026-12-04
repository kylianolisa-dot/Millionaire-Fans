"""Email queue + Google SMTP sender. Sending happens in the background and NEVER blocks or breaks money or game flows."""
import asyncio
import logging
import smtplib
import time
from email.message import EmailMessage
from email.utils import formataddr

from . import config, db, emailtpl, settings

log = logging.getLogger("mail")
RETRY_AFTER = [60, 300, 900]          # seconds before retry 1, 2, 3
MAX_ATTEMPTS = 4


def configured():
    return bool(config.SMTP_USER and config.SMTP_PASSWORD)


def enqueue(kind, to_email, user_id=None, dedupe_key=None, **vars):
    """Queue one email. Safe to call anywhere: any error is logged and swallowed. Returns True if queued."""
    try:
        if not settings.get("email_enabled"):
            return False
        subject, html, text = emailtpl.render(kind, **vars)
        subject = " ".join(subject.split())[:150]
        now = int(time.time())
        db.run("INSERT INTO email_queue(kind,user_id,to_email,subject,html,body_text,next_try_at,dedupe_key,created_at) "
               "VALUES(?,?,?,?,?,?,?,?,?)", (kind, user_id, to_email, subject, html, text, now, dedupe_key, now))
        return True
    except Exception as ex:            # duplicate dedupe_key (already queued) lands here too
        if "UNIQUE" not in str(ex):
            log.exception("could not queue %s email", kind)
        return False


def build_message(to_email, subject, html, text):
    m = EmailMessage()
    m["From"] = formataddr((config.MAIL_FROM_NAME, config.SMTP_USER))
    m["To"] = to_email
    m["Subject"] = subject
    m.set_content(text)
    m.add_alternative(html, subtype="html")
    return m


def _smtp_send(msg):
    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
        s.starttls()
        s.login(config.SMTP_USER, config.SMTP_PASSWORD)
        s.send_message(msg)


def send_now(to_email, subject, html, text):
    """Blocking send. Raises on failure."""
    _smtp_send(build_message(to_email, subject, html, text))


def process_due(limit=10, sender=None):
    """Send due emails. Blocking (run via asyncio.to_thread). Returns how many were handled."""
    sender = sender or send_now
    now = int(time.time())
    rows = db.rows("SELECT * FROM email_queue WHERE status='pending' AND next_try_at<=? ORDER BY id LIMIT ?", (now, limit))
    for r in rows:
        if not configured() and sender is send_now:
            if config.MAIL_DEBUG_LOG:
                log.warning("EMAIL (not sent, SMTP not set up) to %s: %s\n%s", r["to_email"], r["subject"], r["body_text"])
            db.run("UPDATE email_queue SET status='skipped', error=? WHERE id=?", ("Email is not set up (SMTP_USER / SMTP_PASSWORD)", r["id"]))
            continue
        try:
            sender(r["to_email"], r["subject"], r["html"], r["body_text"])
            db.run("UPDATE email_queue SET status='sent', attempts=attempts+1, sent_at=?, error=NULL WHERE id=?", (int(time.time()), r["id"]))
        except Exception as ex:
            n = r["attempts"] + 1
            if n >= MAX_ATTEMPTS:
                db.run("UPDATE email_queue SET status='failed', attempts=?, error=? WHERE id=?", (n, str(ex)[:300], r["id"]))
            else:
                db.run("UPDATE email_queue SET attempts=?, error=?, next_try_at=? WHERE id=?",
                       (n, str(ex)[:300], int(time.time()) + RETRY_AFTER[n - 1], r["id"]))
    return len(rows)


async def worker():
    while True:
        try:
            await asyncio.to_thread(process_due)
        except Exception:
            log.exception("mail worker error")
        await asyncio.sleep(3)


# ------------------------------------------------------------------ event helpers (all failure-proof)
def _safe(fn):
    def wrap(*a, **k):
        try:
            return fn(*a, **k)
        except Exception:
            log.exception("email notification failed")
    return wrap


@_safe
def welcome(user_id):
    u = db.one("SELECT id,email,name FROM users WHERE id=?", (user_id,))
    if u:
        enqueue("welcome", u["email"], u["id"], f"welcome:{u['id']}", name=u["name"])


@_safe
def payment(reference):
    """Email about a deposit or withdrawal in its current state. Each state is emailed once."""
    p = db.one("SELECT p.*, u.email, u.name FROM payments p JOIN users u ON u.id=p.user_id WHERE p.reference=?", (reference,))
    if not p:
        return
    if p["kind"] == "deposit" and p["status"] == "success":
        enqueue("deposit", p["email"], p["user_id"], f"pay:{reference}:success", name=p["name"], amount_kobo=p["amount_kobo"], reference=reference)
    elif p["kind"] == "withdrawal" and p["status"] in emailtpl.WITHDRAWAL_STAGES:
        enqueue("withdrawal", p["email"], p["user_id"], f"pay:{reference}:{p['status']}", name=p["name"],
                stage=p["status"], amount_kobo=p["amount_kobo"], reference=reference)


@_safe
def prize_won(slot_id):
    r = db.one("SELECT sl.*, m.home, m.away, u.email, u.name FROM slots sl JOIN matches m ON m.id=sl.match_id "
               "JOIN users u ON u.id=sl.winner_user_id WHERE sl.id=? AND sl.status='won'", (slot_id,))
    if r:
        enqueue("prize_won", r["email"], r["winner_user_id"], f"won:{slot_id}", name=r["name"], amount_kobo=r["amount_kobo"],
                round_no=r["round_no"], home=r["home"], away=r["away"])


@_safe
def trivia_soon(match_id):
    """Remind every fan who can play in this match. Runs once per match (and each fan once)."""
    from . import game
    m = db.one("SELECT * FROM matches WHERE id=?", (match_id,))
    sides = [r["side"] for r in db.q("SELECT DISTINCT side FROM slots WHERE match_id=? AND status='open'", (match_id,))]
    minutes = settings.get("trivia_reminder_minutes")
    ids = set()
    for side in sides:
        ids |= game.eligible_users(match_id, side)
    for uid in ids:
        u = db.one("SELECT id,email,name,notify_optional FROM users WHERE id=?", (uid,))
        if u and u["notify_optional"]:
            enqueue("trivia_soon", u["email"], u["id"], f"soon:{match_id}:{uid}", name=u["name"], home=m["home"], away=m["away"],
                    match_id=match_id, minutes=minutes)


def due_trivia_reminders():
    """Called by the scheduler every second: queue reminders for games starting within the reminder window."""
    now = int(time.time())
    mins = settings.get("trivia_reminder_minutes")
    for r in db.q("SELECT g.match_id FROM games g JOIN matches m ON m.id=g.match_id WHERE g.status='pending' "
                  "AND m.trivia_start_at IS NOT NULL AND m.trivia_start_at>? AND m.trivia_start_at<=?", (now, now + mins * 60)):
        key = f"soon-sent:{r['match_id']}"
        if db.one("SELECT 1 FROM kv WHERE key=?", (key,)):
            continue
        db.run("INSERT OR IGNORE INTO kv(key,value) VALUES(?,?)", (key, str(now)))
        trivia_soon(r["match_id"])
