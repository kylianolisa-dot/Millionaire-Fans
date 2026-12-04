"""Bachs client (https://docs.bachs.io).

With an API key it talks to Bachs (sandbox or production, chosen by the key prefix). MOCK mode (no key) fakes
every call so the app runs without internet or a Bachs account. The app counts money in kobo; Bachs takes
decimal naira strings ("1500.00"), so all conversion happens here.
"""
import hashlib
import hmac
import secrets
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import requests

from . import config

MOCK = config.BACHS_MODE != "live"
API = "https://sandbox-api.bachs.io" if config.BACHS_API_KEY.startswith("sk_sandbox_") else "https://api.bachs.io"
SIGNATURE_TOLERANCE = 300  # seconds


class BachsError(Exception):
    """uncertain=True: the request may still have taken effect (timeout, 5xx...). Never refund on that."""

    def __init__(self, msg, uncertain=False):
        super().__init__(msg)
        self.uncertain = uncertain


def to_amount(kobo):
    return f"{int(kobo) // 100}.{int(kobo) % 100:02d}"


def to_kobo(amount):
    """Decimal naira string -> kobo. Returns -1 for anything that is not an exact amount."""
    try:
        k = Decimal(str(amount)) * 100
        return int(k) if k == k.to_integral_value() else -1
    except (InvalidOperation, ValueError, OverflowError):
        return -1


def _call(method, path, idempotency_key=None, **kw):
    headers = {"Authorization": f"Bearer {config.BACHS_API_KEY}", "Content-Type": "application/json"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    try:
        r = requests.request(method, API + path, timeout=20, headers=headers, **kw)
    except requests.RequestException as e:
        raise BachsError(f"Could not reach Bachs: {e}", uncertain=True)
    try:
        body = r.json()
    except ValueError:
        body = None
    if not 200 <= r.status_code < 300:
        detail = body.get("detail") if isinstance(body, dict) else None
        raise BachsError(str(detail or f"Bachs error {r.status_code}"),
                         uncertain=r.status_code in (408, 409, 429) or not 400 <= r.status_code < 500)
    if not isinstance(body, dict):
        raise BachsError("Unreadable reply from Bachs", uncertain=True)
    return body


def verify_signature(raw_body: bytes, headers) -> bool:
    """Webhook authenticity: HMAC-SHA256 of "{timestamp}.{raw body}" with the endpoint's signing secret."""
    secret = config.BACHS_WEBHOOK_SECRET
    if not secret:
        return False
    v2 = headers.get("x-bachs-signature-v2", "")
    if v2:
        parts = [p.strip().split("=", 1) for p in v2.split(",") if "=" in p]
        ts = next((v for k, v in parts if k == "t"), "")
        sigs = [v for k, v in parts if k == "v1"]
    else:
        ts = headers.get("x-bachs-timestamp", "")
        sigs = [headers.get("x-bachs-signature", "")]
    try:
        if abs(time.time() - int(ts)) > SIGNATURE_TOLERANCE:
            return False
    except ValueError:
        return False
    expected = hmac.new(secret.encode(), ts.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return any(s and hmac.compare_digest(expected.encode(), s.encode()) for s in sigs)


def create_checkout(email, name, amount_kobo, reference, return_url):
    if MOCK:
        return {"checkout_id": "chk_mock_" + secrets.token_hex(6),
                "checkout_url": f"{config.APP_URL}/mock-pay.html?reference={reference}"}
    back = f"{return_url}?reference={reference}"
    return _call("POST", "/v1/checkout-sessions", idempotency_key=reference,
                 json={"pricing": {"currency": "NGN", "amount": to_amount(amount_kobo)},
                       "billing_currency": "NGN", "customer": {"email": email, "name": name},
                       "reference": reference, "success_url": back, "cancel_url": back + "&cancelled=1"})


def get_checkout(checkout_id):
    return _call("GET", f"/v1/checkout-sessions/{quote(checkout_id, safe='')}")


def list_banks():
    if MOCK:
        return [{"name": "Access Bank", "code": "044"}, {"name": "GTBank", "code": "058"},
                {"name": "First Bank", "code": "011"}, {"name": "UBA", "code": "033"},
                {"name": "Zenith Bank", "code": "057"}]
    return [{"name": b["name"], "code": b["code"]} for b in
            _call("GET", "/v1/reference/banks", params={"country": "NG"})["banks"]]


def resolve_account(account_number, bank_code):
    if MOCK:
        return {"account_name": "TEST ACCOUNT HOLDER"}
    d = _call("POST", "/v1/misc/bank-accounts/resolve",
              json={"account_number": account_number, "bank_code": bank_code, "country": "NG"})
    if not d.get("resolved") or not d.get("account_name"):
        raise BachsError(d.get("message") or "Account not found")
    return d


def create_destination(account_number, bank_code):
    if MOCK:
        return {"id": "pd_mock_" + secrets.token_hex(4)}
    return _call("POST", "/v1/payouts/destinations",
                 json={"type": "bank_account", "currency": "NGN", "bank_code": bank_code,
                       "account_number": account_number})


def get_destination(destination_id):
    if MOCK:
        return {"id": destination_id, "is_usable": True}
    return _call("GET", f"/v1/payouts/destinations/{quote(destination_id, safe='')}")


def create_payout(amount_kobo, destination_id, reference, narration):
    """Pay out to a bank account. Final result arrives via webhook (payout.paid / payout.failed)."""
    if MOCK:
        return {"id": "pay_mock_" + secrets.token_hex(4), "status": "completed"}
    return _call("POST", "/v1/payouts", idempotency_key=reference,
                 json={"destination": destination_id, "amount": to_amount(amount_kobo),
                       "reference": reference, "narration": narration})


def find_payout(reference):
    """The payout with our reference, or None. Raises if the reply cannot be understood."""
    if MOCK:
        return None
    d = _call("GET", "/v1/payouts", params={"reference": reference})
    for key in ("data", "items", "payouts", "results"):
        if isinstance(d.get(key), list):
            found = [p for p in d[key] if p.get("reference") == reference]
            if d[key] and not found:
                break
            return found[0] if found else None
    if d.get("reference") == reference:
        return d
    raise BachsError("Unrecognised payout list reply", uncertain=True)
