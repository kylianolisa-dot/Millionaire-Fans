"""Millionaire Fans web server (Starlette). Run:  uvicorn app.main:app --port 8000"""
import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import secrets
import time
from urllib.parse import urlparse

from sse_starlette import EventSourceResponse
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import bachs, clubs, mailer, betting, config, content, db, feed, game, homepage, ledger, security, seed, settings, settlement, wallet

log = logging.getLogger("fm")
ROUTES = []


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


# ------------------------------------------------------------------ plumbing
def client_ip(request):
    """Behind a reverse proxy set TRUST_PROXY=1: we then use the address the proxy appended (the LAST
    X-Forwarded-For entry; earlier entries can be forged by the client)."""
    if config.TRUST_PROXY:
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[-1].strip()
    return request.client.host if request.client else "?"


def check_origin(request):
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.headers.get("host", ""):
        raise ApiError(403, "Cross-site request blocked")


def csrf(request):
    """State-changing calls must be JSON from our own origin (browsers can't forge that cross-site)."""
    check_origin(request)
    if not request.headers.get("content-type", "").startswith("application/json"):
        raise ApiError(415, "Send JSON")


def current_user(request):
    u = security.user_for_token(request.cookies.get("fm_session"))
    return u if u and u["status"] == "active" else None


def api(path, methods=("GET",), auth=None, check_csrf=True):
    """auth: None = optional login, 'user' = login required, 'admin' = admin only."""
    def deco(fn):
        async def handler(request):
            try:
                if check_csrf and request.method not in ("GET", "HEAD"):
                    csrf(request)
                user = current_user(request)
                if auth and not user:
                    raise ApiError(401, "Please log in")
                if auth == "admin" and user["role"] != "admin":
                    raise ApiError(403, "Admins only")
                res = fn(request, user)
                if inspect.isawaitable(res):
                    res = await res
                return res if isinstance(res, Response) else JSONResponse(res)
            except ApiError as e:
                return JSONResponse({"error": e.msg}, status_code=e.status)
            except (betting.StakeError, wallet.WalletError, game.GameError, settlement.SettleError, homepage.HomeError) as e:
                return JSONResponse({"error": e.msg if hasattr(e, "msg") else str(e)},
                                    status_code=getattr(e, "status", 400))
            except Exception:
                log.exception("unhandled error on %s", request.url.path)
                return JSONResponse({"error": "Something went wrong. Please try again."}, status_code=500)
        ROUTES.append(Route(path, handler, methods=list(methods)))
        return fn
    return deco


async def body(request):
    try:
        d = await request.json()
    except Exception:
        raise ApiError(400, "Invalid request")
    if not isinstance(d, dict):
        raise ApiError(400, "Invalid request")
    return d


def as_int(v, name="value"):
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ApiError(400, f"{name} must be a number")
    try:
        f = float(v)
    except ValueError:
        raise ApiError(400, f"{name} must be a number")
    if f != int(f):
        raise ApiError(400, f"{name} must be a whole number")
    return int(f)


def text(d, key, lo, hi, label=None):
    v = d.get(key)
    if not isinstance(v, str) or not lo <= len(v.strip()) <= hi:
        raise ApiError(400, f"{label or key} must be {lo}-{hi} characters")
    return v.strip()


def public_user(u):
    return {"id": u["id"], "name": u["name"], "email": u["email"], "phone": u["phone"], "role": u["role"],
            "club": u.get("club"), "badge_word": u.get("badge_word"), "slogan": u.get("slogan"),
            "badge_public": bool(u.get("badge_public")), "notify_optional": bool(u.get("notify_optional", 1)),
            "balance_kobo": u["balance_kobo"], "bank_name": u["bank_name"], "account_number": u["account_number"],
            "account_name": u["account_name"], "has_bank": bool(u["recipient_code"]), "created_at": u["created_at"]}


def fresh(user):
    return dict(db.one("SELECT * FROM users WHERE id=?", (user["id"],)))


# ------------------------------------------------------------------ auth
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def set_cookie(resp, token):
    resp.set_cookie("fm_session", token, max_age=config.SESSION_DAYS * 86400, httponly=True,
                    samesite="lax", secure=config.COOKIE_SECURE, path="/")


@api("/api/signup", ["POST"])
async def signup(request, user):
    if security.rate_limited("signup:" + client_ip(request), 30, 600):
        raise ApiError(429, "Too many attempts. Try again later.")
    d = await body(request)
    name = text(d, "name", 2, 60, "Name")
    email = text(d, "email", 5, 120, "Email").lower()
    phone = re.sub(r"[\s\-+]", "", str(d.get("phone", "")))
    pw = d.get("password", "")
    if not EMAIL.match(email):
        raise ApiError(400, "Enter a valid email")
    if not (phone.isdigit() and 10 <= len(phone) <= 15):
        raise ApiError(400, "Enter a valid phone number")
    if not isinstance(pw, str) or not 8 <= len(pw) <= config.MAX_PASSWORD_LEN:
        raise ApiError(400, f"Password must be 8 to {config.MAX_PASSWORD_LEN} characters")
    if d.get("age_confirmed") is not True:
        raise ApiError(400, "You must confirm that you are 18 or older")
    device = str(d.get("device_id", ""))[:64]
    device = device if re.fullmatch(r"[A-Za-z0-9\-]{8,64}", device) else None
    h, salt = security.hash_password(pw)
    try:
        uid = db.run("INSERT INTO users(email,phone,name,pw_hash,pw_salt,device_id,signup_ip,age_confirmed,created_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", (email, phone, name, h, salt, device, client_ip(request), 1, int(time.time())))
    except Exception:
        raise ApiError(409, "That email or phone number is already registered")
    mailer.welcome(uid)
    resp = JSONResponse({"ok": True})
    set_cookie(resp, security.new_session(uid))
    return resp


@api("/api/login", ["POST"])
async def login(request, user):
    d = await body(request)
    email = str(d.get("email", "")).strip().lower()
    if security.rate_limited(f"login:{client_ip(request)}:{email}", 8, 300):
        raise ApiError(429, "Too many attempts. Wait a few minutes.")
    r = db.one("SELECT * FROM users WHERE email=?", (email,))
    pw = str(d.get("password", ""))
    if len(pw) > config.MAX_PASSWORD_LEN:               # never spend time hashing an oversized password
        raise ApiError(401, "Wrong email or password")
    if not r or not security.check_password(pw, r["pw_hash"], r["pw_salt"]):
        raise ApiError(401, "Wrong email or password")
    if r["status"] != "active":
        raise ApiError(403, "This account is suspended")
    device = str(d.get("device_id", ""))
    if re.fullmatch(r"[A-Za-z0-9\-]{8,64}", device) and not r["device_id"]:
        db.run("UPDATE users SET device_id=? WHERE id=?", (device, r["id"]))
    resp = JSONResponse({"ok": True, "role": r["role"]})
    set_cookie(resp, security.new_session(r["id"]))
    return resp


@api("/api/logout", ["POST"])
def logout(request, user):
    security.end_session(request.cookies.get("fm_session"))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("fm_session", path="/")
    return resp


@api("/api/me")
def me(request, user):
    return {"user": public_user(fresh(user)) if user else None,
            "forgot_enabled": bool(settings.get("forgot_password_enabled"))}


@api("/api/me", ["PUT"], auth="user")
async def update_me(request, user):
    d = await body(request)
    name = text(d, "name", 2, 60, "Name")
    phone = re.sub(r"[\s\-+]", "", str(d.get("phone", "")))
    if not (phone.isdigit() and 10 <= len(phone) <= 15):
        raise ApiError(400, "Enter a valid phone number")
    try:
        db.run("UPDATE users SET name=?, phone=? WHERE id=?", (name, phone, user["id"]))
    except Exception:
        raise ApiError(409, "That phone number is already registered")
    return {"ok": True}


@api("/api/me/history", auth="user")
def my_history(request, user):
    stakes = db.rows("SELECT s.match_id, m.home, m.away, m.status, m.outcome, s.side, SUM(s.amount_kobo) amount_kobo "
                     "FROM stakes s JOIN matches m ON m.id=s.match_id WHERE s.user_id=? GROUP BY s.match_id, s.side "
                     "ORDER BY s.match_id DESC LIMIT 50", (user["id"],))
    wins = db.rows("SELECT sl.match_id, m.home, m.away, sl.round_no, sl.amount_kobo, sl.answer_ms FROM slots sl "
                   "JOIN matches m ON m.id=sl.match_id WHERE sl.winner_user_id=? ORDER BY sl.id DESC LIMIT 50",
                   (user["id"],))
    return {"stakes": stakes, "wins": wins}


# ------------------------------------------------------------------ public content & matches
@api("/api/content")
def get_content(request, user):
    return content.get_all()


@api("/api/time")
def server_time(request, user):
    return {"ms": game.now_ms()}


def match_core(m):
    return {k: m[k] for k in ("id", "home", "away", "competition", "kickoff_at", "staking_closes_at", "status",
                              "home_score", "away_score", "outcome", "trivia_start_at")}


def my_state(mid, uid):
    st = db.one("SELECT side, SUM(amount_kobo) amt FROM stakes WHERE match_id=? AND user_id=? GROUP BY side", (mid, uid))
    if not st:
        return {"side": None, "staked_kobo": 0, "can_play": False}
    open_sides = {r["side"] for r in db.q("SELECT side FROM slots WHERE match_id=? AND status='open'", (mid,))}
    won = db.one("SELECT 1 FROM slots WHERE match_id=? AND winner_user_id=? AND status='won'", (mid, uid))
    return {"side": st["side"], "staked_kobo": st["amt"], "can_play": st["side"] in open_sides and not won}


def match_view(m, uid=None):
    d = match_core(m)
    now = int(time.time())
    d["staking_open"] = m["status"] == "open" and now < m["staking_closes_at"]
    d["pots"] = betting.pots(m["id"])
    g = db.one("SELECT mode, play_side, status, error FROM games WHERE match_id=?", (m["id"],))
    d["game"] = dict(g) if g else None
    d["winners"] = []
    d["unclaimed_total_kobo"] = 0
    if g:
        s = game.match_summary(m["id"])
        d["winners"], d["unclaimed_total_kobo"] = s["winners"], s["unclaimed_total"]
        d["slots_open"] = db.one("SELECT COUNT(*) n FROM slots WHERE match_id=? AND status='open'", (m["id"],))["n"]
        d["slot_amount_kobo"] = db.one("SELECT COALESCE(MAX(amount_kobo),0) a FROM slots WHERE match_id=?", (m["id"],))["a"]
    d["me"] = my_state(m["id"], uid) if uid else None
    return d


@api("/api/matches")
def list_matches(request, user):
    uid = user["id"] if user else None
    open_ = db.q("SELECT * FROM matches WHERE status='open' ORDER BY kickoff_at ASC LIMIT 40")
    done = db.q("SELECT * FROM matches WHERE status='finished' ORDER BY kickoff_at DESC LIMIT 20")
    return {"open": [match_view(m, uid) for m in open_], "finished": [match_view(m, uid) for m in done]}


def get_match(mid):
    m = db.one("SELECT * FROM matches WHERE id=?", (mid,))
    if not m:
        raise ApiError(404, "Match not found")
    return m


@api("/api/matches/{mid:int}")
def one_match(request, user):
    return match_view(get_match(request.path_params["mid"]), user["id"] if user else None)


@api("/api/matches/{mid:int}/stake", ["POST"], auth="user")
async def stake(request, user):
    mid = request.path_params["mid"]
    d = await body(request)
    if security.rate_limited(f"stake:{user['id']}", 20, 60):
        raise ApiError(429, "Slow down")
    pots = betting.place_stake(user, mid, d.get("side"), as_int(d.get("amount_kobo"), "amount"))
    game.hub.publish(mid, "pots", pots)
    return {"ok": True, "pots": pots, "balance_kobo": fresh(user)["balance_kobo"]}


# ------------------------------------------------------------------ live trivia
def snapshot(mid, user):
    g = game.ACTIVE.get(mid)
    return {"server_ms": game.now_ms(), "match": match_view(get_match(mid), user["id"] if user else None),
            "state": g.public_state() if g else None,
            "answered": bool(g and user and user["id"] in g.answers)}


@api("/api/matches/{mid:int}/stream")
async def stream(request, user):
    mid = request.path_params["mid"]
    get_match(mid)
    qu = game.hub.subscribe(mid)

    async def gen():
        try:
            yield {"event": "snapshot", "data": json.dumps(snapshot(mid, user))}
            sent, nxt = 0, time.time() + 0.2
            while True:
                try:
                    ev, data = await asyncio.wait_for(qu.get(), max(0.05, nxt - time.time()))
                    yield {"event": ev, "data": json.dumps(data)}
                except asyncio.TimeoutError:
                    if user:       # latency probe: client must echo the nonce straight back
                        yield {"event": "ping", "data": json.dumps({"nonce": game.new_ping(user["id"])})}
                    sent += 1
                    nxt = time.time() + (0.4 if sent < 4 else 4)
        finally:
            game.hub.unsubscribe(mid, qu)

    return EventSourceResponse(gen(), ping=20, headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})


@api("/api/pong", ["POST"], auth="user")
async def pong(request, user):
    d = await body(request)
    game.handle_pong(user["id"], str(d.get("nonce", "")))
    return {"ok": True}


@api("/api/answer", ["POST"], auth="user")
async def answer(request, user):
    d = await body(request)
    if security.rate_limited(f"answer:{user['id']}", 30, 60):
        raise ApiError(429, "Slow down")
    return game.submit_answer(user["id"], as_int(d.get("match_id"), "match"), as_int(d.get("round_id"), "round"),
                              d.get("option") if isinstance(d.get("option"), int) else -1)


# ------------------------------------------------------------------ wallet
@api("/api/wallet", auth="user")
def wallet_info(request, user):
    u = fresh(user)
    return {"balance_kobo": u["balance_kobo"], "bank": public_user(u),
            "ledger": db.rows("SELECT type, amount_kobo, note, created_at FROM ledger WHERE user_id=? "
                              "ORDER BY id DESC LIMIT 40", (u["id"],)),
            "payments": db.rows("SELECT kind, reference, amount_kobo, status, created_at FROM payments "
                                "WHERE user_id=? ORDER BY id DESC LIMIT 20", (u["id"],)),
            "min_withdraw_kobo": settings.get("min_withdraw_kobo"), "mock": bachs.MOCK}


@api("/api/wallet/deposit", ["POST"], auth="user")
async def deposit(request, user):
    d = await body(request)
    return await asyncio.to_thread(wallet.start_deposit, fresh(user), as_int(d.get("amount_kobo"), "amount"),
                                   f"{config.APP_URL}/pay-return.html")


@api("/api/wallet/verify", ["POST"], auth="user")
async def verify(request, user):
    d = await body(request)
    return await asyncio.to_thread(wallet.verify_deposit, user, str(d.get("reference", "")))


@api("/api/mock/pay", ["POST"], auth="user")
async def mock_pay(request, user):
    """Test-mode checkout. Disabled whenever real Bachs payments are configured."""
    if not bachs.MOCK:
        raise ApiError(404, "Not found")
    d = await body(request)
    ref = str(d.get("reference", ""))
    p = db.one("SELECT * FROM payments WHERE reference=? AND user_id=? AND kind='deposit'", (ref, user["id"]))
    if not p:
        raise ApiError(404, "Unknown payment")
    return {"result": wallet.credit_deposit(ref, p["amount_kobo"])}


@api("/api/banks")
async def banks(request, user):
    try:
        return {"banks": await asyncio.to_thread(bachs.list_banks)}
    except (bachs.BachsError, KeyError):
        raise ApiError(502, "Could not load the bank list. Try again shortly.")


@api("/api/wallet/bank", ["POST"], auth="user")
async def save_bank(request, user):
    d = await body(request)
    return await asyncio.to_thread(wallet.save_bank, user, str(d.get("bank_code", "")), str(d.get("bank_name", ""))[:80],
                                   str(d.get("account_number", "")))


@api("/api/wallet/withdraw", ["POST"], auth="user")
async def withdraw(request, user):
    d = await body(request)
    if security.rate_limited(f"wd:{user['id']}", 5, 3600):
        raise ApiError(429, "Too many withdrawal requests")
    return await asyncio.to_thread(wallet.request_withdrawal, fresh(user), as_int(d.get("amount_kobo"), "amount"))


@api("/api/bachs/webhook", ["POST"], check_csrf=False)
async def bachs_webhook(request, user):
    raw = await request.body()
    if not bachs.verify_signature(raw, request.headers):
        return JSONResponse({"error": "bad signature"}, status_code=401)
    try:
        event = json.loads(raw)
    except ValueError:
        return JSONResponse({"error": "bad json"}, status_code=400)
    await asyncio.to_thread(wallet.handle_webhook, event)
    return {"ok": True}


# ------------------------------------------------------------------ admin
def money_sum(sql, args=()):
    return db.one(sql, args)["t"] or 0


@api("/api/admin/dashboard", auth="admin")
def a_dashboard(request, user):
    return {
        "users": db.one("SELECT COUNT(*) n FROM users WHERE role='user'")["n"],
        "deposits_kobo": money_sum("SELECT SUM(amount_kobo) t FROM ledger WHERE type='deposit'"),
        "staked_kobo": money_sum("SELECT SUM(amount_kobo) t FROM stakes"),
        "prizes_paid_kobo": money_sum("SELECT SUM(amount_kobo) t FROM ledger WHERE type='prize'"),
        "platform_fee_kobo": money_sum("SELECT SUM(amount_kobo) t FROM ledger WHERE type='platform_fee'"),
        "unclaimed_kobo": money_sum("SELECT SUM(amount_kobo) t FROM ledger WHERE type='unclaimed'"),
        "platform_total_kobo": money_sum("SELECT SUM(amount_kobo) t FROM ledger WHERE user_id IS NULL"),
        "wallet_liability_kobo": money_sum("SELECT SUM(balance_kobo) t FROM users"),
        "pending_withdrawals": db.rows("SELECT COUNT(*) n, COALESCE(SUM(amount_kobo),0) t FROM payments "
                                       "WHERE kind='withdrawal' AND status IN ('pending_approval','needs_attention')")[0],
        "open_matches": db.one("SELECT COUNT(*) n FROM matches WHERE status='open'")["n"],
        "running_games": len(game.ACTIVE),
        "open_flags": db.one("SELECT COUNT(*) n FROM flags WHERE resolved=0")["n"],
        "mock_payments": bachs.MOCK,
    }


def parse_match_fields(d, existing=None):
    home = text(d, "home", 2, 40, "Home team")
    away = text(d, "away", 2, 40, "Away team")
    if home.lower() == away.lower():
        raise ApiError(400, "Teams must be different")
    kickoff = as_int(d.get("kickoff_at"), "kickoff")
    closes = as_int(d.get("staking_closes_at") or kickoff, "staking close")
    if closes > kickoff + 6 * 3600:
        raise ApiError(400, "Staking must close within 6 hours after kickoff")
    return home, away, str(d.get("competition", ""))[:60], kickoff, closes


ROUNDS_N = game.ROUNDS


@api("/api/admin/matches", auth="admin")
def a_matches(request, user):
    out = []
    for m in db.q("SELECT * FROM matches ORDER BY kickoff_at DESC LIMIT 200"):
        v = match_view(m)
        v["stakers"] = db.one("SELECT COUNT(DISTINCT user_id) n FROM stakes WHERE match_id=?", (m["id"],))["n"]
        v["questions_set"] = ROUNDS_N - len(game.missing_questions(m["id"]))
        out.append(v)
    return {"matches": out}


@api("/api/admin/matches", ["POST"], auth="admin")
async def a_create_match(request, user):
    home, away, comp, kickoff, closes = parse_match_fields(await body(request))
    mid = db.run("INSERT INTO matches(home,away,competition,kickoff_at,staking_closes_at,created_at) VALUES(?,?,?,?,?,?)",
                 (home, away, comp, kickoff, closes, int(time.time())))
    return {"id": mid}


@api("/api/admin/matches/{mid:int}", ["PUT"], auth="admin")
async def a_edit_match(request, user):
    mid = request.path_params["mid"]
    m = get_match(mid)
    if m["status"] != "open":
        raise ApiError(409, "Only open matches can be edited")
    home, away, comp, kickoff, closes = parse_match_fields(await body(request))
    if (home, away) != (m["home"], m["away"]) and db.one("SELECT 1 FROM stakes WHERE match_id=?", (mid,)):
        raise ApiError(409, "Team names can't change once fans have staked")
    db.run("UPDATE matches SET home=?, away=?, competition=?, kickoff_at=?, staking_closes_at=? WHERE id=?",
           (home, away, comp, kickoff, closes, mid))
    return {"ok": True}


@api("/api/admin/matches/{mid:int}/finish", ["POST"], auth="admin")
async def a_finish(request, user):
    d = await body(request)
    hs, as_ = as_int(d.get("home_score"), "home score"), as_int(d.get("away_score"), "away score")
    if not (0 <= hs <= 99 and 0 <= as_ <= 99):
        raise ApiError(400, "Scores must be between 0 and 99")
    mid = request.path_params["mid"]
    p = settlement.finish_match(mid, hs, as_)
    game.hub.publish(mid, "match_finished", {"outcome": settlement.outcome_of(hs, as_)})
    return {"ok": True, "mode": p["mode"], "platform_base_kobo": p["platform_base"]}


@api("/api/admin/matches/{mid:int}/cancel", ["POST"], auth="admin")
def a_cancel(request, user):
    settlement.cancel_match(request.path_params["mid"])
    return {"ok": True}


@api("/api/admin/matches/{mid:int}/trivia", ["POST"], auth="admin")
async def a_trivia(request, user):
    """action: start_now | schedule (needs start_at) | resume"""
    mid = request.path_params["mid"]
    d = await body(request)
    g = db.one("SELECT status FROM games WHERE match_id=?", (mid,))
    if not g:
        raise ApiError(409, "Finish the match first")
    action = d.get("action")
    if action == "schedule":
        if g["status"] != "pending":
            raise ApiError(409, "Trivia has already started or finished")
        db.run("UPDATE matches SET trivia_start_at=? WHERE id=?", (as_int(d.get("start_at"), "start time"), mid))
        return {"ok": True}
    if action in ("start_now", "resume"):
        db.run("UPDATE matches SET trivia_start_at=? WHERE id=?", (int(time.time()), mid))
        ok, msg = game.start_game(mid)
        if not ok:
            raise ApiError(409, msg)
        return {"ok": True}
    raise ApiError(400, "Unknown action")


@api("/api/admin/matches/{mid:int}/questions", auth="admin")
def a_match_questions(request, user):
    mid = request.path_params["mid"]
    get_match(mid)
    played = {(r["round_no"], r["attempt"]) for r in db.q("SELECT round_no, attempt FROM rounds WHERE match_id=?", (mid,))}
    return {
        "max_retakes": settings.get("max_retakes"), "required": settings.get("require_manual_questions"),
        "assigned": [dict(r, played=(r["round_no"], r["attempt"]) in played) for r in db.q(
            "SELECT round_no, attempt, question_id FROM match_questions WHERE match_id=? ORDER BY round_no, attempt", (mid,))],
        "played": [{"round_no": a, "attempt": b} for a, b in sorted(played)],
        "bank": [{"id": q["id"], "text": q["text"], "options": json.loads(q["options"]), "correct_index": q["correct_index"]}
                 for q in db.q("SELECT * FROM questions WHERE active=1 ORDER BY id DESC")],
    }


@api("/api/admin/matches/{mid:int}/questions", ["PUT"], auth="admin")
async def a_match_questions_save(request, user):
    """assignments: [{round_no, attempt, question_id|null}]. Attempt 0 is the round, 1+ are retakes."""
    mid = request.path_params["mid"]
    get_match(mid)
    items = (await body(request)).get("assignments")
    if not isinstance(items, list):
        raise ApiError(400, "Send a list of assignments")
    max_retakes = settings.get("max_retakes")
    played = {(r["round_no"], r["attempt"]) for r in db.q("SELECT round_no, attempt FROM rounds WHERE match_id=?", (mid,))}
    final = {(r["round_no"], r["attempt"]): r["question_id"] for r in db.q(
        "SELECT round_no, attempt, question_id FROM match_questions WHERE match_id=?", (mid,))}
    for it in items:
        rn, at = as_int(it.get("round_no"), "round"), as_int(it.get("attempt"), "attempt")
        if not 1 <= rn <= game.ROUNDS or not 0 <= at <= max_retakes:
            raise ApiError(400, "Round or retake number is out of range")
        if (rn, at) in played:
            raise ApiError(409, f"Round {rn}{' retake ' + str(at) if at else ''} has already been played")
        qid = it.get("question_id")
        if qid in (None, "", 0):
            final.pop((rn, at), None)
            continue
        qid = as_int(qid, "question")
        if not db.one("SELECT 1 FROM questions WHERE id=? AND active=1", (qid,)):
            raise ApiError(400, "That question is not available")
        final[(rn, at)] = qid
    ids = list(final.values())
    if len(ids) != len(set(ids)):
        raise ApiError(400, "The same question cannot be used twice in one match")
    with db.tx() as c:
        c.execute("DELETE FROM match_questions WHERE match_id=?", (mid,))
        for (rn, at), qid in final.items():
            c.execute("INSERT INTO match_questions(match_id,round_no,attempt,question_id) VALUES(?,?,?,?)", (mid, rn, at, qid))
    return {"ok": True, "missing": game.missing_questions(mid)}


@api("/api/admin/matches/{mid:int}", auth="admin")
def a_match_detail(request, user):
    mid = request.path_params["mid"]
    m = get_match(mid)
    return {
        "match": match_view(m),
        "stakers": db.rows("SELECT u.id, u.name, u.email, s.side, SUM(s.amount_kobo) amount_kobo FROM stakes s "
                           "JOIN users u ON u.id=s.user_id WHERE s.match_id=? GROUP BY u.id ORDER BY amount_kobo DESC", (mid,)),
        "slots": db.rows("SELECT sl.*, u.name winner_name, u.email winner_email FROM slots sl LEFT JOIN users u "
                         "ON u.id=sl.winner_user_id WHERE sl.match_id=? ORDER BY sl.round_no, sl.side", (mid,)),
        "rounds": db.rows("SELECT round_no, attempt, sides, question_id FROM rounds WHERE match_id=? ORDER BY id", (mid,)),
        "unclaimed": db.rows("SELECT * FROM unclaimed WHERE match_id=? ORDER BY id", (mid,)),
        "flags": db.rows("SELECT f.*, u.name FROM flags f LEFT JOIN users u ON u.id=f.user_id WHERE f.match_id=?", (mid,)),
    }


@api("/api/admin/unclaimed", auth="admin")
def a_unclaimed(request, user):
    return {
        "total_kobo": money_sum("SELECT SUM(amount_kobo) t FROM unclaimed"),
        "by_club": db.rows("SELECT club, COUNT(*) n, SUM(amount_kobo) total_kobo FROM unclaimed GROUP BY club "
                           "ORDER BY total_kobo DESC"),
        "by_reason": db.rows("SELECT reason, COUNT(*) n, SUM(amount_kobo) total_kobo FROM unclaimed GROUP BY reason"),
        "rows": db.rows("SELECT un.*, m.home, m.away, m.kickoff_at FROM unclaimed un JOIN matches m ON m.id=un.match_id "
                        "ORDER BY un.id DESC LIMIT 300"),
    }


@api("/api/admin/wins", auth="admin")
def a_wins(request, user):
    return {"wins": db.rows(
        "SELECT sl.id, sl.match_id, m.home, m.away, sl.round_no, sl.side, sl.amount_kobo, sl.answer_ms, sl.resolved_at, "
        "u.id user_id, u.name, u.email FROM slots sl JOIN matches m ON m.id=sl.match_id JOIN users u ON u.id=sl.winner_user_id "
        "WHERE sl.status='won' ORDER BY sl.id DESC LIMIT 300")}


@api("/api/admin/users", auth="admin")
def a_users(request, user):
    qs = request.query_params.get("q", "").strip()
    like = f"%{qs}%"
    rows = db.rows(
        "SELECT u.id, u.name, u.email, u.phone, u.role, u.status, u.balance_kobo, u.created_at, u.account_name, "
        "(SELECT COALESCE(SUM(amount_kobo),0) FROM stakes WHERE user_id=u.id) staked_kobo, "
        "(SELECT COALESCE(SUM(amount_kobo),0) FROM slots WHERE winner_user_id=u.id AND status='won') won_kobo, "
        "(SELECT COUNT(*) FROM flags WHERE user_id=u.id AND resolved=0) open_flags FROM users u "
        "WHERE (? = '' OR u.name LIKE ? OR u.email LIKE ? OR u.phone LIKE ?) ORDER BY u.id DESC LIMIT 200",
        (qs, like, like, like))
    return {"users": rows}


@api("/api/admin/users/{uid:int}", auth="admin")
def a_user(request, user):
    uid = request.path_params["uid"]
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        raise ApiError(404, "User not found")
    prof = public_user(dict(u))
    prof.update({"status": u["status"], "signup_ip": u["signup_ip"], "device_id": u["device_id"],
                 "age_confirmed": bool(u["age_confirmed"])})
    return {
        "profile": prof,
        "stakes": db.rows("SELECT s.match_id, m.home, m.away, s.side, s.amount_kobo, s.created_at FROM stakes s "
                          "JOIN matches m ON m.id=s.match_id WHERE s.user_id=? ORDER BY s.id DESC LIMIT 100", (uid,)),
        "wins": db.rows("SELECT sl.match_id, m.home, m.away, sl.round_no, sl.amount_kobo, sl.answer_ms FROM slots sl "
                        "JOIN matches m ON m.id=sl.match_id WHERE sl.winner_user_id=? ORDER BY sl.id DESC", (uid,)),
        "payments": db.rows("SELECT kind, reference, amount_kobo, status, created_at FROM payments WHERE user_id=? "
                            "ORDER BY id DESC LIMIT 50", (uid,)),
        "ledger": db.rows("SELECT type, amount_kobo, note, created_at FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 100", (uid,)),
        "flags": db.rows("SELECT * FROM flags WHERE user_id=? ORDER BY id DESC", (uid,)),
    }


@api("/api/admin/users/{uid:int}/status", ["POST"], auth="admin")
async def a_user_status(request, user):
    uid = request.path_params["uid"]
    st = (await body(request)).get("status")
    if st not in ("active", "suspended"):
        raise ApiError(400, "Bad status")
    if uid == user["id"]:
        raise ApiError(409, "You can't suspend yourself")
    with db.tx() as c:
        c.execute("UPDATE users SET status=? WHERE id=?", (st, uid))
        if st == "suspended":
            c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    return {"ok": True}


@api("/api/admin/withdrawals", auth="admin")
def a_withdrawals(request, user):
    return {"withdrawals": db.rows(
        "SELECT p.id, p.reference, p.amount_kobo, p.status, p.detail, p.created_at, u.id user_id, u.name, u.email, "
        "u.bank_name, u.account_number, u.account_name FROM payments p JOIN users u ON u.id=p.user_id "
        "WHERE p.kind='withdrawal' ORDER BY (p.status='pending_approval') DESC, p.id DESC LIMIT 200")}


@api("/api/admin/withdrawals/{ref}", ["POST"], auth="admin")
async def a_withdrawal_action(request, user):
    ref = request.path_params["ref"]
    act = (await body(request)).get("action")
    p = db.one("SELECT status FROM payments WHERE reference=? AND kind='withdrawal'", (ref,))
    if not p:
        raise ApiError(404, "Not found")
    if act == "approve":
        if p["status"] != "pending_approval":
            raise ApiError(409, "Not awaiting approval")
        await asyncio.to_thread(wallet.send_transfer, ref)
    elif act == "decline":
        if p["status"] not in ("pending_approval", "needs_attention"):
            raise ApiError(409, "Can't decline in this state")
        await asyncio.to_thread(wallet.decline_withdrawal, ref)
    else:
        raise ApiError(400, "Unknown action")
    return {"ok": True, "status": db.one("SELECT status FROM payments WHERE reference=?", (ref,))["status"]}


@api("/api/admin/payments", auth="admin")
def a_payments(request, user):
    return {"payments": db.rows("SELECT p.*, u.name, u.email FROM payments p JOIN users u ON u.id=p.user_id "
                                "ORDER BY p.id DESC LIMIT 200")}


@api("/api/admin/questions", auth="admin")
def a_questions(request, user):
    rows = db.rows("SELECT * FROM questions ORDER BY id DESC")
    for r in rows:
        r["options"] = json.loads(r["options"])
    return {"questions": rows}


def parse_question(d):
    qt = text(d, "text", 5, 300, "Question")
    opts = d.get("options")
    if not isinstance(opts, list) or not 2 <= len(opts) <= 4 or not all(isinstance(o, str) and o.strip() for o in opts):
        raise ApiError(400, "Give 2-4 answer options")
    ci = as_int(d.get("correct_index"), "correct answer")
    if not 0 <= ci < len(opts):
        raise ApiError(400, "Correct answer must be one of the options")
    return qt, json.dumps([o.strip()[:120] for o in opts]), ci


@api("/api/admin/questions", ["POST"], auth="admin")
async def a_q_add(request, user):
    d = await body(request)
    items = d["items"] if isinstance(d.get("items"), list) else [d]       # single or bulk import
    parsed = [parse_question(i) for i in items[:500]]
    with db.tx() as c:
        for qt, opts, ci in parsed:
            c.execute("INSERT INTO questions(text,options,correct_index) VALUES(?,?,?)", (qt, opts, ci))
    return {"added": len(parsed)}


@api("/api/admin/questions/{qid:int}", ["PUT"], auth="admin")
async def a_q_edit(request, user):
    d = await body(request)
    qt, opts, ci = parse_question(d)
    db.run("UPDATE questions SET text=?, options=?, correct_index=?, active=? WHERE id=?",
           (qt, opts, ci, 0 if d.get("active") is False else 1, request.path_params["qid"]))
    return {"ok": True}


@api("/api/admin/questions/{qid:int}", ["DELETE"], auth="admin")
def a_q_del(request, user):
    db.run("UPDATE questions SET active=0 WHERE id=?", (request.path_params["qid"],))   # soft delete keeps history
    return {"ok": True}


@api("/api/admin/content", auth="admin")
def a_content(request, user):
    return content.get_all()


@api("/api/admin/content", ["PUT"], auth="admin")
async def a_content_save(request, user):
    try:
        content.update(await body(request))
    except ValueError as e:
        raise ApiError(400, str(e))
    return {"ok": True}


@api("/api/admin/settings", auth="admin")
def a_settings(request, user):
    return settings.all()


@api("/api/admin/settings", ["PUT"], auth="admin")
async def a_settings_save(request, user):
    try:
        return settings.update(await body(request))
    except ValueError as e:
        raise ApiError(400, str(e))


@api("/api/admin/flags", auth="admin")
def a_flags(request, user):
    return {"flags": db.rows("SELECT f.*, u.name, u.email FROM flags f LEFT JOIN users u ON u.id=f.user_id "
                             "ORDER BY f.resolved, f.id DESC LIMIT 300")}


@api("/api/admin/flags/{fid:int}/resolve", ["POST"], auth="admin")
def a_flag_resolve(request, user):
    db.run("UPDATE flags SET resolved=1 WHERE id=?", (request.path_params["fid"],))
    return {"ok": True}



# ------------------------------------------------------------------ football results feed (admin)
@api("/api/admin/feed", auth="admin")
def a_feed(request, user):
    return feed.overview()


@api("/api/admin/feed/fixtures", ["POST"], auth="admin")
async def a_feed_fixtures(request, user):
    code = str((await body(request)).get("competition", ""))
    if code not in dict(feed.COMPETITIONS):
        raise ApiError(400, "Unknown competition")
    try:
        fx = await asyncio.to_thread(feed.provider().fixtures, code)
    except feed.FeedError as e:
        raise ApiError(502, str(e))
    have = {r["external_id"] for r in db.q("SELECT external_id FROM matches WHERE external_id IS NOT NULL")}
    return {"fixtures": [dict(f, added=f["external_id"] in have) for f in fx]}


@api("/api/admin/feed/add", ["POST"], auth="admin")
async def a_feed_add(request, user):
    try:
        return {"id": feed.add_fixture(await body(request))}
    except feed.FeedError as e:
        raise ApiError(409, str(e))


@api("/api/admin/feed/sync", ["POST"], auth="admin")
async def a_feed_sync(request, user):
    try:
        n = await asyncio.to_thread(feed.sync_results)
    except feed.FeedError as e:
        raise ApiError(502, str(e))
    for mid in feed.settle_due():
        game.hub.publish(mid, "match_finished", {})
    return {"checked": n}


@api("/api/admin/matches/{mid:int}/hold", ["POST"], auth="admin")
async def a_hold(request, user):
    hold = 1 if (await body(request)).get("hold") else 0
    db.run("UPDATE matches SET settle_hold=? WHERE id=? AND status='open'", (hold, request.path_params["mid"]))
    return {"ok": True, "hold": bool(hold)}


@api("/api/admin/matches/{mid:int}/settle-feed", ["POST"], auth="admin")
def a_settle_feed(request, user):
    mid = request.path_params["mid"]
    try:
        p = feed.settle_from_feed(mid)
    except feed.FeedError as e:
        raise ApiError(409, str(e))
    game.hub.publish(mid, "match_finished", {})
    return {"ok": True, "mode": p["mode"]}


async def feed_loop():
    """Every 15s: auto-settle anything due. Every 2 minutes: ask the feed for fresh scores."""
    last = 0
    while True:
        try:
            if time.time() - last >= 120:
                last = time.time()
                try:
                    await asyncio.to_thread(feed.sync_results)
                except feed.FeedError as e:
                    db.run("INSERT INTO kv(key,value) VALUES('feed_last_error',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(e),))
            for mid in feed.settle_due():
                game.hub.publish(mid, "match_finished", {})
        except Exception:
            log.exception("feed loop error")
        await asyncio.sleep(15)



# ------------------------------------------------------------------ homepage content
@api("/api/home")
def home_data(request, user):
    d = homepage.public_home()
    rows = db.q("SELECT * FROM matches WHERE status='open' AND staking_closes_at>? ORDER BY kickoff_at ASC LIMIT 4", (int(time.time()),))
    d["matches"] = [match_view(m, user["id"] if user else None) for m in rows]
    return d


@api("/api/admin/upload", ["POST"], auth="admin", check_csrf=False)
async def a_upload(request, user):
    """Raw image bytes in the body. Needs our custom header, which other websites cannot send."""
    check_origin(request)
    if request.headers.get("x-requested-with") != "fm":
        raise ApiError(403, "Blocked")
    if int(request.headers.get("content-length") or 0) > config.MAX_UPLOAD_BYTES:
        raise ApiError(413, "Image must be under 4 MB")
    return {"url": homepage.save_upload(await request.body())}


@api("/api/admin/homepage", auth="admin")
def a_homepage(request, user):
    return {"slides": db.rows("SELECT * FROM slides ORDER BY sort, id"),
            "leagues": db.rows("SELECT * FROM leagues ORDER BY sort, id"),
            "winners": db.rows("SELECT w.*, u.email AS fan_email FROM winners w LEFT JOIN users u ON u.id=w.user_id "
                               "ORDER BY w.won_on DESC, w.id DESC")}


def _crud(kind, table, saver):
    @api(f"/api/admin/{kind}", ["POST"], auth="admin")
    async def create(request, user):
        return {"id": saver(await body(request))}

    @api(f"/api/admin/{kind}/{{rid:int}}", ["PUT"], auth="admin")
    async def update(request, user):
        saver(await body(request), request.path_params["rid"])
        return {"ok": True}

    @api(f"/api/admin/{kind}/{{rid:int}}", ["DELETE"], auth="admin")
    def delete(request, user):
        db.run(f"DELETE FROM {table} WHERE id=?", (request.path_params["rid"],))
        return {"ok": True}


_crud("slides", "slides", homepage.save_slide)
_crud("leagues", "leagues", homepage.save_league)
_crud("winners", "winners", homepage.save_winner)


# ------------------------------------------------------------------ passwords
def check_new_password(pw):
    if not isinstance(pw, str) or not 8 <= len(pw) <= config.MAX_PASSWORD_LEN:
        raise ApiError(400, f"Password must be 8 to {config.MAX_PASSWORD_LEN} characters")


@api("/api/forgot", ["POST"])
async def forgot_password(request, user):
    """Always answers the same way, so nobody can use this to find out who has an account."""
    if not settings.get("forgot_password_enabled"):
        raise ApiError(403, "Password reset is switched off. Please contact support.")
    d = await body(request)
    email = str(d.get("email", "")).strip().lower()[:120]
    if security.rate_limited(f"forgot-ip:{client_ip(request)}", 6, 900):
        raise ApiError(429, "Too many requests. Please wait a few minutes.")
    same = {"ok": True, "message": "If that email has an account, we've sent a link to reset the password."}
    if not EMAIL.match(email) or security.rate_limited(f"forgot-mail:{email}", 3, 3600):
        return same
    u = db.one("SELECT id,name,email,status FROM users WHERE email=?", (email,))
    if u and u["status"] == "active":
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        minutes = settings.get("reset_link_minutes")
        with db.tx() as c:
            c.execute("UPDATE password_resets SET used_at=? WHERE user_id=? AND used_at IS NULL", (now, u["id"]))
            c.execute("INSERT INTO password_resets(token_hash,user_id,expires_at,created_at) VALUES(?,?,?,?)",
                      (security._th(token), u["id"], now + minutes * 60, now))
        mailer.enqueue("password_reset", u["email"], u["id"], name=u["name"], minutes=minutes,
                       link=f"{config.APP_URL}/#/reset/{token}")
    return same


@api("/api/reset", ["POST"])
async def reset_password(request, user):
    d = await body(request)
    if security.rate_limited(f"reset-ip:{client_ip(request)}", 10, 900):
        raise ApiError(429, "Too many attempts. Please wait a few minutes.")
    pw, token = d.get("password"), str(d.get("token", ""))[:100]
    check_new_password(pw)
    now = int(time.time())
    r = db.one("SELECT * FROM password_resets WHERE token_hash=?", (security._th(token),))
    if not r or r["used_at"] or r["expires_at"] < now:
        raise ApiError(400, "This reset link has expired or was already used. Please ask for a new one.")
    h, salt = security.hash_password(pw)
    with db.tx() as c:
        if not c.execute("UPDATE password_resets SET used_at=? WHERE token_hash=? AND used_at IS NULL", (now, r["token_hash"])).rowcount:
            raise ApiError(400, "This reset link has expired or was already used. Please ask for a new one.")
        c.execute("UPDATE users SET pw_hash=?, pw_salt=? WHERE id=?", (h, salt, r["user_id"]))
        c.execute("DELETE FROM sessions WHERE user_id=?", (r["user_id"],))
        c.execute("UPDATE password_resets SET used_at=? WHERE user_id=? AND used_at IS NULL", (now, r["user_id"]))
    u = db.one("SELECT email,name FROM users WHERE id=?", (r["user_id"],))
    mailer.enqueue("password_changed", u["email"], r["user_id"], name=u["name"])
    return {"ok": True}


@api("/api/me/password", ["POST"], auth="user")
async def change_password(request, user):
    d = await body(request)
    if security.rate_limited(f"chpw:{user['id']}", 6, 900):
        raise ApiError(429, "Too many attempts. Please wait a few minutes.")
    cur, new = str(d.get("current", "")), d.get("new")
    check_new_password(new)
    r = fresh(user)
    if len(cur) > config.MAX_PASSWORD_LEN or not security.check_password(cur, r["pw_hash"], r["pw_salt"]):
        raise ApiError(400, "Your current password is not correct")
    h, salt = security.hash_password(new)
    db.run("UPDATE users SET pw_hash=?, pw_salt=? WHERE id=?", (h, salt, user["id"]))
    security.end_other_sessions(user["id"], request.cookies.get("fm_session"))
    mailer.enqueue("password_changed", r["email"], user["id"], name=r["name"])
    return {"ok": True}


# ------------------------------------------------------------------ club badge
@api("/api/badge/options")
def badge_options(request, user):
    return {"clubs": clubs.CLUBS, "words": clubs.BADGE_WORDS, "slogan_max": clubs.SLOGAN_MAX}


@api("/api/me/badge", ["PUT"], auth="user")
async def save_badge(request, user):
    d = await body(request)
    try:
        club, word, slogan = clubs.validate(d)
    except clubs.BadgeError as e:
        raise ApiError(400, str(e))
    db.run("UPDATE users SET club=?, badge_word=?, slogan=?, badge_public=?, notify_optional=? WHERE id=?",
           (club, word, slogan, 1 if d.get("badge_public") is True else 0, 0 if d.get("notify_optional") is False else 1, user["id"]))
    return {"ok": True}


@api("/api/admin/users/{uid:int}/clear-badge", ["POST"], auth="admin")
def a_clear_badge(request, user):
    db.run("UPDATE users SET slogan=NULL, badge_public=0 WHERE id=?", (request.path_params["uid"],))
    return {"ok": True}


# ------------------------------------------------------------------ admin: email
@api("/api/admin/email", auth="admin")
def a_email(request, user):
    return {"configured": mailer.configured(), "enabled": bool(settings.get("email_enabled")), "from": config.SMTP_USER,
            "name": config.MAIL_FROM_NAME,
            "counts": {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM email_queue GROUP BY status")},
            "recent": db.rows("SELECT id, kind, to_email, subject, status, attempts, error, created_at, sent_at FROM email_queue "
                              "ORDER BY id DESC LIMIT 100")}


@api("/api/admin/email/test", ["POST"], auth="admin")
async def a_email_test(request, user):
    d = await body(request)
    to = str(d.get("to", "")).strip().lower()
    if not EMAIL.match(to):
        raise ApiError(400, "Enter a valid email address")
    if not mailer.configured():
        raise ApiError(400, "Email is not set up yet. Add SMTP_USER and SMTP_PASSWORD to the environment and restart.")
    subject, html, text_ = mailer.emailtpl.render("test")
    try:
        await asyncio.to_thread(mailer.send_now, to, subject, html, text_)
    except Exception as e:
        raise ApiError(502, f"Sending failed: {str(e)[:200]}")
    return {"ok": True}


@api("/api/admin/email/retry", ["POST"], auth="admin")
def a_email_retry(request, user):
    db.run("UPDATE email_queue SET status='pending', attempts=0, next_try_at=? WHERE status='failed'", (int(time.time()),))
    return {"ok": True}


# ------------------------------------------------------------------ startup
def bootstrap_admin():
    if db.one("SELECT 1 FROM users WHERE role='admin'"):
        return
    pw = config.ADMIN_PASSWORD or secrets.token_urlsafe(12)
    h, salt = security.hash_password(pw)
    db.run("INSERT INTO users(email,phone,name,pw_hash,pw_salt,role,age_confirmed,created_at) VALUES(?,?,?,?,?,?,?,?)",
           (config.ADMIN_EMAIL, "0000000000", "Admin", h, salt, "admin", 1, int(time.time())))
    if not config.ADMIN_PASSWORD:
        print(f"\n*** First run: admin login  {config.ADMIN_EMAIL}  /  {pw}  (change ADMIN_PASSWORD in env) ***\n", flush=True)


@contextlib.asynccontextmanager
async def lifespan(app):
    logging.basicConfig(level=logging.INFO)
    db.conn()
    # saved Paystack recipients cannot be used with Bachs: those users add their bank account again
    db.run("UPDATE users SET recipient_code=NULL WHERE recipient_code LIKE 'RCP%'")
    seed.seed_questions_if_empty()
    seed.load_packs()
    bootstrap_admin()
    game.on_boot()
    task = asyncio.create_task(game.scheduler())
    ftask = asyncio.create_task(feed_loop())
    mtask = asyncio.create_task(mailer.worker())
    if not mailer.configured():
        log.warning("Email is not set up: no emails will be sent. Set SMTP_USER and SMTP_PASSWORD (Google app password).")
    if bachs.MOCK:
        log.warning("Bachs MOCK mode: no real money moves. Set BACHS_API_KEY and BACHS_WEBHOOK_SECRET to go live.")
    if not config.FOOTBALL_API_KEY:
        log.warning("No FOOTBALL_DATA_API_KEY: the fixtures feed shows DEMO data.")
    yield
    task.cancel()
    ftask.cancel()
    mtask.cancel()


class SecurityHeaders:
    """Pure ASGI middleware (does not buffer the live SSE stream)."""
    CSP = ("default-src 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; "
           "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def wrapped(message):
            if message["type"] == "http.response.start":
                h = message.setdefault("headers", [])
                for k, v in ((b"content-security-policy", self.CSP.encode()), (b"x-content-type-options", b"nosniff"),
                             (b"referrer-policy", b"same-origin"), (b"x-frame-options", b"DENY")):
                    h.append((k, v))
            await send(message)
        await self.app(scope, receive, wrapped)


os.makedirs(config.UPLOAD_DIR, exist_ok=True)
app = Starlette(routes=ROUTES + [Mount("/uploads", StaticFiles(directory=config.UPLOAD_DIR)),
                                 Mount("/", StaticFiles(directory=str(config.BASE / "static"), html=True))],
                lifespan=lifespan)
app = SecurityHeaders(app)
