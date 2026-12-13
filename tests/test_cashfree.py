"""Cashfree wallet top-up: credited once and only when Cashfree says paid; refunds never lose money."""

import base64
import hashlib
import hmac
import json
from decimal import Decimal

import httpx
import pytest

from app.api.v1.endpoints import user_wallet
from app.core import config
from app.models.payment_model import Payment
from app.models.wallet_model import Wallet
from app.services import cashfree_service as cf
from tests import factories as f

W = "/api/v1/user/wallet"
A = "/api/v1/admin/payments"
HOOK = "/api/v1/payments/cashfree/webhook"
SECRET = "cf_test_secret"


class FakeCashfree:
    """The few Cashfree endpoints we use, kept in memory."""

    def __init__(self):
        self.orders, self.attempts, self.refunds = {}, {}, {}
        self.down = False
        self.refund_status = "SUCCESS"
        self.refund_error = None
        self.refund_posts = 0

    def __call__(self, request: httpx.Request):
        if self.down:
            raise httpx.ConnectTimeout("down")
        assert request.headers["x-client-secret"] == SECRET
        parts = request.url.path.removeprefix("/pg/orders").strip("/").split("/")
        if request.method == "POST" and parts == [""]:
            body = json.loads(request.content)
            self.orders[body["order_id"]] = {**body, "order_status": "ACTIVE", "payment_session_id": "session_1"}
            self.attempts[body["order_id"]] = []
            return httpx.Response(200, json=self.orders[body["order_id"]])
        order_id = parts[0]
        if order_id not in self.orders:
            return httpx.Response(404, json={"message": "order not found"})
        if len(parts) == 1:
            return httpx.Response(200, json=self.orders[order_id])
        if parts[1] == "payments":
            return httpx.Response(200, json=self.attempts[order_id])
        if request.method == "GET":
            refund = self.refunds.get(parts[2])
            return httpx.Response(200, json=refund) if refund else httpx.Response(404, json={"message": "none"})
        self.refund_posts += 1
        if self.refund_error:
            return httpx.Response(400, json={"message": self.refund_error})
        body = json.loads(request.content)
        self.refunds[body["refund_id"]] = {**body, "refund_status": self.refund_status}
        return httpx.Response(200, json=self.refunds[body["refund_id"]])

    def attempt(self, order_id, status, **extra):
        self.attempts[order_id].insert(0, {
            "cf_payment_id": 9001 + len(self.attempts[order_id]), "payment_status": status, "payment_group": "upi", **extra})
        if status == "SUCCESS":
            self.orders[order_id]["order_status"] = "PAID"


@pytest.fixture
def gateway(monkeypatch):
    fake = FakeCashfree()
    for name, value in {
        "PAYMENT_GATEWAY": "cashfree", "CASHFREE_ENV": "sandbox", "CASHFREE_APP_ID": "app", "CASHFREE_SECRET_KEY": SECRET,
        "CASHFREE_NOTIFY_URL": "https://api.test/hook", "_transport": httpx.MockTransport(fake),
    }.items():
        monkeypatch.setattr(cf, name, value)
    monkeypatch.setattr(user_wallet, "PAYMENT_GATEWAY", "cashfree")
    return fake


def _balance(db, user):
    db.expire_all()
    row = db.query(Wallet).filter(Wallet.user_reference_id == user.user_id).first()
    return row.balance if row else Decimal("0")


def _start(client, hdr, amount="250", **extra):
    r = client.post(f"{W}/topup/order", headers=hdr, json={"amount": amount, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _confirm(client, hdr, order):
    return client.post(f"{W}/topup/{order['payment_id']}/confirm", headers=hdr)


def _hook(client, order_id, secret=SECRET, key="order"):
    body = json.dumps({"type": "PAYMENT_SUCCESS_WEBHOOK", "data": {key: {"order_id": order_id}}}).encode()
    sig = base64.b64encode(hmac.new(secret.encode(), b"1700000000" + body, hashlib.sha256).digest()).decode()
    return client.post(HOOK, content=body, headers={"x-webhook-signature": sig, "x-webhook-timestamp": "1700000000"})


def _paid(client, db, gateway, amount="250"):
    user, _, hdr = f.customer(db)
    order = _start(client, hdr, amount)
    gateway.attempt(order["order_id"], "SUCCESS")
    assert _confirm(client, hdr, order).json()["status"] == "completed"
    return user, hdr, order


def test_order_is_sent_as_the_customer_picked_it(client, db, gateway):
    user, _, hdr = f.customer(db)
    order = _start(client, hdr, "250.50", method="card")
    assert order["gateway"] == "cashfree" and order["payment_session_id"] == "session_1" and order["environment"] == "sandbox"
    sent = gateway.orders[order["order_id"]]
    assert sent["order_amount"] == 250.5 and sent["customer_details"]["customer_phone"] == user.phone[-10:]
    assert sent["order_meta"] == {"notify_url": "https://api.test/hook", "payment_methods": "cc,dc"}
    row = db.query(Payment).one()
    assert (row.status, row.method, row.paid_at) == ("pending", "card", None)
    assert client.post(f"{W}/topup/order", headers=hdr, json={"amount": "10", "method": "cash"}).status_code == 422


def test_public_config_says_sandbox_or_production_and_never_a_key(client, monkeypatch):
    from app.api.v1.endpoints import public_config
    monkeypatch.setattr(public_config, "PAYMENT_GATEWAY", "cashfree")
    monkeypatch.setattr(public_config, "CASHFREE_ENV", "sandbox")
    monkeypatch.setattr(config, "CASHFREE_SECRET_KEY", SECRET)
    body = client.get("/api/v1/public/config").json()
    assert body["payment_environment"] == "sandbox"
    assert SECRET not in json.dumps(body)
    monkeypatch.setattr(public_config, "PAYMENT_GATEWAY", "none")
    assert client.get("/api/v1/public/config").json()["payment_environment"] is None


def test_app_webhook_and_job_credit_once(client, db, gateway):
    user, hdr, order = _paid(client, db, gateway)
    assert _hook(client, order["order_id"]).status_code == 200
    assert _confirm(client, hdr, order).json()["status"] == "completed"
    cf.sync_open(db, min_age_minutes=0)
    assert _balance(db, user) == Decimal("250.00")
    row = db.query(Payment).one()
    assert (row.status, row.method, row.gateway_txn_id) == ("completed", "upi", "9001") and row.paid_at


def test_webhook_alone_credits(client, db, gateway):
    user, _, hdr = f.customer(db)
    order = _start(client, hdr)
    gateway.attempt(order["order_id"], "SUCCESS")
    assert _hook(client, order["order_id"]).status_code == 200
    assert _balance(db, user) == Decimal("250.00")


def test_webhook_is_never_believed_by_itself(client, db, gateway):
    user, _, hdr = f.customer(db)
    order = _start(client, hdr)
    assert _hook(client, order["order_id"], secret="forged").status_code == 400
    assert client.post(HOOK, content=b"{}").status_code == 400
    # correctly signed "success", but Cashfree itself says the order is not paid
    assert _hook(client, order["order_id"]).status_code == 200
    assert _balance(db, user) == Decimal("0")
    assert _hook(client, "someone-elses-order").json()["ignored"] is True
    gateway.down = True
    assert _hook(client, order["order_id"]).status_code == 502  # Cashfree sends it again


def test_unpaid_outcomes(client, db, gateway):
    user, _, hdr = f.customer(db)
    order = _start(client, hdr)
    oid = order["order_id"]
    assert _confirm(client, hdr, order).json()["status"] == "cancelled"
    gateway.attempt(oid, "PENDING")
    assert _confirm(client, hdr, order).json()["status"] == "pending"
    gateway.attempts[oid].clear()
    gateway.attempt(oid, "FAILED", payment_message="Bank declined")
    assert _confirm(client, hdr, order).json() | {"payment_id": 0, "amount": 0} == {
        "success": True, "status": "failed", "payment_id": 0, "amount": 0, "failure_reason": "Bank declined"}
    assert _balance(db, user) == Decimal("0")
    # paid after all (retry inside checkout, slow UPI): the job finds it
    gateway.attempt(oid, "SUCCESS")
    assert cf.sync_open(db, min_age_minutes=0) == {"checked": 1, "errors": 0}
    assert _balance(db, user) == Decimal("250.00")


def test_expired_order_is_closed_and_not_asked_again(client, db, gateway):
    _, _, hdr = f.customer(db)
    order = _start(client, hdr)
    gateway.orders[order["order_id"]]["order_status"] = "EXPIRED"
    assert cf.sync_open(db, min_age_minutes=0)["checked"] == 1
    db.expire_all()
    assert db.query(Payment).one().status == "failed"
    assert cf.sync_open(db, min_age_minutes=0)["checked"] == 0


def test_wrong_amount_and_other_customers_are_refused(client, db, gateway):
    user, _, hdr = f.customer(db)
    order = _start(client, hdr)
    gateway.attempt(order["order_id"], "SUCCESS")
    _, _, stranger = f.customer(db)
    assert _confirm(client, stranger, order).status_code == 404
    gateway.orders[order["order_id"]]["order_amount"] = 1
    assert _confirm(client, hdr, order).status_code == 409
    assert _balance(db, user) == Decimal("0")


def test_cashfree_down_when_starting(client, db, gateway):
    _, _, hdr = f.customer(db)
    gateway.down = True
    r = client.post(f"{W}/topup/order", headers=hdr, json={"amount": "100"})
    assert r.status_code == 502 and r.json()["code"] == "GATEWAY_ERROR"
    assert db.query(Payment).one().status == "failed"


def test_admin_refund_goes_to_the_bank_once(client, db, gateway):
    user, _, order = _paid(client, db, gateway)
    _, admin = f.admin(db)
    url = f"{A}/{order['payment_id']}"
    r = client.put(f"{url}/refund", headers=admin, json={"amount": "100", "reason": "Asked for it"})
    assert r.status_code == 200 and r.json()["refund_status"] == "completed", r.text
    assert _balance(db, user) == Decimal("150.00")
    assert client.get(url, headers=admin).json()["status"] == "partially_refunded"
    assert client.put(f"{url}/refund", headers=admin, json={"amount": "151", "reason": "Too much"}).status_code == 400
    assert client.put(f"{url}/refund", headers=admin, json={"reason": "The rest"}).status_code == 200
    assert _balance(db, user) == Decimal("0.00")
    assert sorted(x["refund_amount"] for x in gateway.refunds.values()) == [100.0, 150.0]
    assert client.get(url, headers=admin).json()["status"] == "refunded"


def test_refused_refund_returns_to_the_wallet_and_can_be_retried(client, db, gateway):
    user, _, order = _paid(client, db, gateway)
    _, admin = f.admin(db)
    url = f"{A}/{order['payment_id']}"
    gateway.refund_error = "Insufficient balance"
    r = client.put(f"{url}/refund", headers=admin, json={"reason": "Asked for it"})
    assert r.status_code == 400 and "Insufficient balance" in r.json()["message"]
    assert _balance(db, user) == Decimal("250.00")
    body = client.get(url, headers=admin).json()
    assert (body["status"], body["refund_amount"], body["refund_status"]) == ("completed", None, "failed")
    gateway.refund_error = None
    assert client.put(f"{url}/refund", headers=admin, json={"reason": "Once more"}).status_code == 200
    assert _balance(db, user) == Decimal("0.00")


def test_refund_survives_an_outage_and_is_finished_later(client, db, gateway):
    user, _, order = _paid(client, db, gateway)
    _, admin = f.admin(db)
    url = f"{A}/{order['payment_id']}"
    gateway.down = True
    r = client.put(f"{url}/refund", headers=admin, json={"reason": "Asked for it"})
    assert r.status_code == 200 and r.json()["refund_status"] == "pending"
    assert _balance(db, user) == Decimal("0.00")
    again = client.put(f"{url}/refund", headers=admin, json={"reason": "Asked for it"})
    assert again.status_code in (400, 409)
    gateway.down, gateway.refund_status = False, "PENDING"
    assert client.post(f"{url}/sync", headers=admin).json()["refund_status"] == "pending"
    gateway.refunds[next(iter(gateway.refunds))]["refund_status"] = "SUCCESS"
    assert _hook(client, order["order_id"], key="refund").status_code == 200
    assert client.get(url, headers=admin).json()["refund_status"] == "completed"
    assert gateway.refund_posts == 1 and _balance(db, user) == Decimal("0.00")


def test_spent_money_cannot_be_refunded(client, db, gateway):
    user, _, order = _paid(client, db, gateway)
    _, admin = f.admin(db)
    db.query(Wallet).filter(Wallet.user_reference_id == user.user_id).update({"balance": Decimal("10")})
    db.commit()
    r = client.put(f"{A}/{order['payment_id']}/refund", headers=admin, json={"reason": "Asked for it"})
    assert r.status_code == 400 and gateway.refund_posts == 0


def test_sync_is_for_super_admins(client, db, gateway):
    _, _, order = _paid(client, db, gateway)
    _, support = f.admin(db, role="support")
    assert client.post(f"{A}/{order['payment_id']}/sync", headers=support).status_code == 403


@pytest.mark.parametrize("changes, message", [
    ({"CASHFREE_SECRET_KEY": None}, "CASHFREE_SECRET_KEY"),
    ({"IS_PRODUCTION": True}, "CASHFREE_ENV=sandbox"),
    ({"CASHFREE_NOTIFY_URL": "https://<your-api-domain>/hook"}, "CASHFREE_NOTIFY_URL"),
])
def test_unsafe_settings_do_not_boot(monkeypatch, changes, message):
    good = {"PAYMENT_GATEWAY": "cashfree", "CASHFREE_ENV": "sandbox", "CASHFREE_APP_ID": "a", "CASHFREE_SECRET_KEY": "b",
            "CASHFREE_NOTIFY_URL": None, "SMS_PROVIDER": "none"}
    for k, v in (good | changes).items():
        monkeypatch.setattr(config, k, v)
    with pytest.raises(RuntimeError, match=message):
        config.validate_settings()
