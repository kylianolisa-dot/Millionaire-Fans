"""Deposits and withdrawals on top of Bachs. Every state change is idempotent."""
import secrets
import time

from . import mailer, db, ledger, bachs, settings


class WalletError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.msg, self.status = msg, status


def _now():
    return int(time.time())


# ------------------------------------------------------------------ deposits
def start_deposit(user, amount_kobo, callback_url):
    if amount_kobo < 10000:
        raise WalletError("Minimum deposit is ₦100")
    if amount_kobo > 500_000_000:
        raise WalletError("Maximum deposit is ₦5,000,000")
    ref = "fm_dep_" + secrets.token_hex(10)
    db.run("INSERT INTO payments(user_id,kind,reference,amount_kobo,status,created_at,updated_at) "
           "VALUES(?,?,?,?,?,?,?)", (user["id"], "deposit", ref, amount_kobo, "pending", _now(), _now()))
    try:
        data = bachs.create_checkout(user["email"], user["name"], amount_kobo, ref, callback_url)
        url, checkout_id = data["checkout_url"], data["checkout_id"]
    except (bachs.BachsError, KeyError) as e:
        db.run("UPDATE payments SET status='failed', detail=?, updated_at=? WHERE reference=?",
               (str(e)[:200], _now(), ref))
        raise WalletError(f"Payment provider error: {e}", 502)
    db.run("UPDATE payments SET provider_ref=?, updated_at=? WHERE reference=?", (checkout_id, _now(), ref))
    return {"reference": ref, "authorization_url": url}


def credit_deposit(reference, paid_kobo, currency="NGN"):
    """Credit the wallet ONCE for a confirmed payment. Safe to call from verify, webhook and mock."""
    res = _credit_deposit(reference, paid_kobo, currency)
    if res == "credited":
        mailer.payment(reference)
    return res


def _credit_deposit(reference, paid_kobo, currency="NGN"):
    with db.tx() as c:
        p = c.execute("SELECT * FROM payments WHERE reference=? AND kind='deposit'", (reference,)).fetchone()
        if p is None:
            return None
        if p["status"] == "success":
            return "already"
        if currency != "NGN" or int(paid_kobo) != p["amount_kobo"]:
            c.execute("UPDATE payments SET status='mismatch', detail=?, updated_at=? WHERE id=?",
                      (f"paid {paid_kobo} {currency}, expected {p['amount_kobo']} NGN", _now(), p["id"]))
            return "mismatch"
        c.execute("UPDATE payments SET status='success', updated_at=? WHERE id=?", (_now(), p["id"]))
        try:
            ledger.post(c, p["user_id"], p["amount_kobo"], "deposit", f"dep-{reference}", None, "Bachs deposit")
        except ledger.Duplicate:
            pass
        return "credited"


def verify_deposit(user, reference):
    p = db.one("SELECT * FROM payments WHERE reference=? AND user_id=? AND kind='deposit'", (reference, user["id"]))
    if p is None:
        raise WalletError("Unknown payment", 404)
    if p["status"] == "success":
        return {"status": "success"}
    if bachs.MOCK or not (p["provider_ref"] or "").startswith("chk_"):
        return {"status": p["status"]}
    try:
        d = bachs.get_checkout(p["provider_ref"])
    except bachs.BachsError as e:
        raise WalletError(f"Could not verify yet: {e}", 502)
    charge = d.get("charge") or {}
    state = str(d.get("status", "")).lower()
    # credit only on a completed session with a successful charge that states what was collected;
    # anything less is left for the signed webhook
    if (state == "completed" and str(charge.get("status", "")).lower() in ("succeeded", "accepted")
            and charge.get("amount_paid") is not None):
        res = credit_deposit(reference, bachs.to_kobo(charge["amount_paid"]),
                             charge.get("currency") or d.get("currency"))
        return {"status": "success" if res in ("credited", "already") else "mismatch"}
    return {"status": "pending"}


# ------------------------------------------------------------------ bank details
def save_bank(user, bank_code, bank_name, account_number):
    account_number = (account_number or "").strip()
    if not (account_number.isdigit() and len(account_number) == 10):
        raise WalletError("Account number must be 10 digits")
    try:
        acct = bachs.resolve_account(account_number, bank_code)
        dest = bachs.create_destination(account_number, bank_code)
        dest_id = dest["id"]
    except (bachs.BachsError, KeyError) as e:
        raise WalletError(f"Could not verify that account: {e}", 502)
    db.run("UPDATE users SET bank_code=?, bank_name=?, account_number=?, account_name=?, recipient_code=? "
           "WHERE id=?", (bank_code, bank_name, account_number, acct["account_name"], dest_id, user["id"]))
    return {"account_name": acct["account_name"]}


# ------------------------------------------------------------------ withdrawals
def request_withdrawal(user, amount_kobo):
    cfg = settings.all()
    if not user["recipient_code"]:
        raise WalletError("Add and verify your bank account first")
    if amount_kobo < cfg["min_withdraw_kobo"]:
        raise WalletError(f"Minimum withdrawal is ₦{cfg['min_withdraw_kobo'] // 100:,}")
    flagged = db.one("SELECT COUNT(*) n FROM flags WHERE user_id=? AND resolved=0", (user["id"],))["n"] > 0
    needs_approval = bool(cfg["withdrawals_require_approval"]) or flagged
    ref = "wd_" + secrets.token_hex(12)
    try:
        with db.tx() as c:
            ledger.post(c, user["id"], -amount_kobo, "withdrawal", f"wd-{ref}", None, "Withdrawal requested")
            c.execute("INSERT INTO payments(user_id,kind,reference,amount_kobo,status,detail,created_at,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?)",
                      (user["id"], "withdrawal", ref, amount_kobo,
                       "pending_approval" if needs_approval else "processing",
                       "flagged account" if flagged else None, _now(), _now()))
    except ledger.InsufficientFunds:
        raise WalletError("Insufficient balance")
    mailer.payment(ref)
    if not needs_approval:
        send_transfer(ref)
    now = db.one("SELECT status FROM payments WHERE reference=?", (ref,))["status"]
    return {"reference": ref, "status": "pending_approval" if now == "pending_approval" else "processing"}


def _refund_withdrawal(ref, why):
    with db.tx() as c:
        p = c.execute("SELECT * FROM payments WHERE reference=? AND kind='withdrawal'", (ref,)).fetchone()
        if p is None or p["status"] in ("failed", "declined", "success"):
            return
        c.execute("UPDATE payments SET status=?, detail=?, updated_at=? WHERE id=?",
                  ("declined" if why == "declined by admin" else "failed", why[:200], _now(), p["id"]))
        try:
            ledger.post(c, p["user_id"], p["amount_kobo"], "withdrawal_refund", f"wdrf-{ref}", None, why)
        except ledger.Duplicate:
            pass
    mailer.payment(ref)


def _set(ref, status, provider_ref=None, detail=None):
    db.run("UPDATE payments SET status=?, provider_ref=COALESCE(?,provider_ref), detail=?, updated_at=? "
           "WHERE reference=? AND kind='withdrawal' AND status IN ('pending_approval','processing','needs_attention')",
           (status, provider_ref, detail, _now(), ref))


def _paid(ref, payout_id=None):
    _set(ref, "success", payout_id)
    mailer.payment(ref)


def send_transfer(ref):
    """Send an approved withdrawal to Bachs. Blocking: call via asyncio.to_thread from async code."""
    p = db.one("SELECT p.*, u.recipient_code FROM payments p JOIN users u ON u.id=p.user_id "
               "WHERE p.reference=? AND p.kind='withdrawal'", (ref,))
    if p is None or p["status"] not in ("pending_approval", "processing") or (p["provider_ref"] or ""):
        return
    if not (p["recipient_code"] or "").startswith("pd_"):
        _refund_withdrawal(ref, "Please add your bank account again, then retry")
        return
    try:
        usable = bachs.get_destination(p["recipient_code"]).get("is_usable") is True
    except bachs.BachsError:
        usable = False
    if not usable:      # nothing has been sent: keep it in the queue so the admin can approve again later
        _set(ref, "pending_approval", detail="Bank account not yet usable at Bachs. Try approving again later.")
        return
    with db.tx() as c:                      # claim it, so it can only be sent once
        n = c.execute("UPDATE payments SET status='processing', provider_ref='sending', detail=NULL, updated_at=? "
                      "WHERE reference=? AND status IN ('pending_approval','processing') "
                      "AND COALESCE(provider_ref,'')=''", (_now(), ref)).rowcount
    if not n:
        return
    mailer.payment(ref)                     # "approved, on its way"
    try:
        d = bachs.create_payout(p["amount_kobo"], p["recipient_code"], ref, "MF winnings")
    except bachs.BachsError as e:
        if e.uncertain:                     # the money may be moving: do NOT refund
            _set(ref, "needs_attention", detail=f"Outcome unknown, check the Bachs dashboard: {e}"[:200])
        else:
            _refund_withdrawal(ref, f"Transfer failed: {e}")
        return
    st = d.get("status")
    if st == "completed":
        _paid(ref, d.get("id"))
    elif st == "failed":
        _refund_withdrawal(ref, f"Transfer failed: {d.get('failure_reason') or 'declined by Bachs'}")
    else:
        db.run("UPDATE payments SET provider_ref=?, updated_at=? WHERE reference=?", (d.get("id"), _now(), ref))


def decline_withdrawal(ref):
    p = db.one("SELECT status, updated_at FROM payments WHERE reference=? AND kind='withdrawal'", (ref,))
    if p and p["status"] == "needs_attention":
        # a payout may already exist: ask Bachs before giving the money back
        try:
            found = bachs.find_payout(ref)
        except bachs.BachsError as e:
            raise WalletError(f"Cannot confirm with Bachs, so not refunding: {e}", 502)
        if found and found.get("status") == "completed":
            _paid(ref, found.get("id"))
            raise WalletError("Bachs shows this payout as completed, so it was marked paid", 409)
        if found and found.get("status") != "failed":
            raise WalletError("Bachs is still processing this payout", 409)
        if not found and not bachs.MOCK and _now() - p["updated_at"] < 3600:
            raise WalletError("Bachs shows no payout yet. Wait an hour, check the dashboard, then try again", 409)
    _refund_withdrawal(ref, "declined by admin")


# ------------------------------------------------------------------ webhook
def handle_webhook(event):
    """Process a (signature-verified) Bachs event. Idempotent."""
    kind, d = event.get("type"), event.get("data") or {}
    ref = d.get("reference")
    if not ref and d.get("withdrawal_id"):
        row = db.one("SELECT reference FROM payments WHERE provider_ref=? AND kind='withdrawal'", (d["withdrawal_id"],))
        ref = row and row["reference"]
    if not ref:
        return "ignored"
    if kind == "collection.succeeded":
        return credit_deposit(ref, bachs.to_kobo(d.get("amount")), d.get("currency")) or "unknown"
    if kind == "payout.paid":
        if db.one("SELECT 1 FROM payments WHERE reference=? AND kind='withdrawal' "
                  "AND status IN ('processing','needs_attention')", (ref,)):
            _paid(ref, d.get("withdrawal_id"))
        return "ok"
    if kind == "payout.failed":
        _refund_withdrawal(ref, "Bachs: payout failed")
        return "ok"
    return "ignored"
