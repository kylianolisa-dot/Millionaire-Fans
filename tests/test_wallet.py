"""Bachs webhook + wallet safety tests (no network needed)."""
import hashlib
import hmac
import json
import time
import unittest
from unittest import mock

from app import config, db, ledger, bachs, wallet
from tests.test_core import fresh_db, mk_user


def sign(body: bytes, secret="whsec_test", ts=None):
    ts = str(int(ts or time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"x-bachs-signature-v2": f"t={ts},v1={sig}"}


class WebhookTests(unittest.TestCase):
    def setUp(self):
        fresh_db()
        self._old = config.BACHS_WEBHOOK_SECRET
        config.BACHS_WEBHOOK_SECRET = "whsec_test"

    def tearDown(self):
        config.BACHS_WEBHOOK_SECRET = self._old

    def pending_deposit(self, uid, amount=500000, ref="fm_dep_abc"):
        db.run("INSERT INTO payments(user_id,kind,reference,amount_kobo,status,created_at,updated_at) "
               "VALUES(?,?,?,?,?,1,1)", (uid, "deposit", ref, amount, "pending"))
        return ref

    def bal(self, uid):
        return db.one("SELECT balance_kobo b FROM users WHERE id=?", (uid,))["b"]

    def test_signature_checked(self):
        body = b'{"type":"collection.succeeded"}'
        self.assertTrue(bachs.verify_signature(body, sign(body)))
        self.assertFalse(bachs.verify_signature(body, sign(body, "wrong")))
        self.assertFalse(bachs.verify_signature(body, {}))
        self.assertFalse(bachs.verify_signature(body + b" ", sign(body)))             # tampered body
        self.assertFalse(bachs.verify_signature(body, sign(body, ts=time.time() - 900)))  # replay
        h = sign(body)["x-bachs-signature-v2"]
        t, v = h.split(",")
        self.assertTrue(bachs.verify_signature(body, {"x-bachs-signature-v2": f"{t},v1=old,{v}"}))  # rotation
        self.assertTrue(bachs.verify_signature(body, {"x-bachs-timestamp": t[2:], "x-bachs-signature": v[3:]}))

    def test_amount_conversion(self):
        self.assertEqual(bachs.to_amount(150005), "1500.05")
        self.assertEqual(bachs.to_kobo("1500.05"), 150005)
        self.assertEqual(bachs.to_kobo("1.001"), -1)
        self.assertEqual(bachs.to_kobo(None), -1)

    def test_deposit_credited_once_even_if_webhook_repeats(self):
        u = mk_user("a")
        ref = self.pending_deposit(u["id"])
        ev = {"type": "collection.succeeded", "data": {"reference": ref, "amount": "5000.00", "currency": "NGN"}}
        self.assertEqual(wallet.handle_webhook(ev), "credited")
        self.assertEqual(wallet.handle_webhook(ev), "already")
        self.assertEqual(self.bal(u["id"]), 500000)

    def test_wrong_amount_or_currency_is_not_credited(self):
        u = mk_user("a")
        ref = self.pending_deposit(u["id"])
        bad = {"type": "collection.succeeded", "data": {"reference": ref, "amount": "1.00", "currency": "NGN"}}
        self.assertEqual(wallet.handle_webhook(bad), "mismatch")
        self.assertEqual(self.bal(u["id"]), 0)

    def test_uncertain_payout_is_not_refunded_but_definite_refusal_is(self):
        u = mk_user("a")
        ref = self._withdrawal(u["id"])["reference"]
        with mock.patch.object(bachs, "create_payout", side_effect=bachs.BachsError("timeout", uncertain=True)):
            wallet.send_transfer(ref)
        self.assertEqual(self.bal(u["id"]), 100000)
        with mock.patch.object(bachs, "find_payout", return_value={"status": "processing"}):
            with self.assertRaises(wallet.WalletError):
                wallet.decline_withdrawal(ref)
        self.assertEqual(self.bal(u["id"]), 100000)
        wallet.handle_webhook({"type": "payout.failed", "data": {"reference": ref}})
        self.assertEqual(self.bal(u["id"]), 300000)
        w = wallet.request_withdrawal(dict(db.one("SELECT * FROM users WHERE id=?", (u["id"],))), 200000)
        with mock.patch.object(bachs, "create_payout", side_effect=bachs.BachsError("refused")):
            wallet.send_transfer(w["reference"])
        self.assertEqual(self.bal(u["id"]), 300000)

    def test_unusable_destination_stays_queued(self):
        u = mk_user("a")
        ref = self._withdrawal(u["id"])["reference"]
        with mock.patch.object(bachs, "get_destination", return_value={"is_usable": False}):
            wallet.send_transfer(ref)
        self.assertEqual(db.one("SELECT status FROM payments WHERE reference=?", (ref,))["status"], "pending_approval")

    def test_unknown_reference_ignored(self):
        self.assertIsNone(wallet.credit_deposit("nope", 100))

    def _withdrawal(self, uid):
        with db.tx() as c:
            ledger.post(c, uid, 300000, "deposit", "seed-dep")
        db.run("UPDATE users SET recipient_code='pd_x' WHERE id=?", (uid,))
        user = dict(db.one("SELECT * FROM users WHERE id=?", (uid,)))
        return wallet.request_withdrawal(user, 200000)

    def test_withdrawal_is_held_for_approval_and_funds_leave_wallet(self):
        u = mk_user("a")
        w = self._withdrawal(u["id"])
        self.assertEqual(w["status"], "pending_approval")
        self.assertEqual(self.bal(u["id"]), 100000)

    def test_decline_refunds_exactly_once(self):
        u = mk_user("a")
        ref = self._withdrawal(u["id"])["reference"]
        wallet.decline_withdrawal(ref)
        wallet.decline_withdrawal(ref)
        self.assertEqual(self.bal(u["id"]), 300000)

    def test_paid_withdrawal_is_not_refunded_by_a_late_failure(self):
        u = mk_user("a")
        ref = self._withdrawal(u["id"])["reference"]
        wallet.send_transfer(ref)                                                    # mock transfer succeeds
        self.assertEqual(db.one("SELECT status FROM payments WHERE reference=?", (ref,))["status"], "success")
        wallet.handle_webhook({"type": "payout.failed", "data": {"reference": ref}})
        self.assertEqual(self.bal(u["id"]), 100000)

    def test_cannot_overdraw_or_withdraw_without_bank(self):
        u = mk_user("a")
        user = dict(db.one("SELECT * FROM users WHERE id=?", (u["id"],)))
        with self.assertRaises(wallet.WalletError):
            wallet.request_withdrawal(user, 200000)                                  # no bank added
        db.run("UPDATE users SET recipient_code='pd_x' WHERE id=?", (u["id"],))
        user = dict(db.one("SELECT * FROM users WHERE id=?", (u["id"],)))
        with self.assertRaises(wallet.WalletError):
            wallet.request_withdrawal(user, 200000)                                  # no money
        self.assertEqual(self.bal(u["id"]), 0)


if __name__ == "__main__":
    unittest.main()
