"""
Wallet top-up through Cashfree Payments. On when PAYMENT_GATEWAY=cashfree.

  1. POST /user/wallet/topup/order -> a pending Payment row is saved, then a
     Cashfree order with the same id; the app opens Cashfree checkout with the
     returned payment_session_id.
  2. POST /user/wallet/topup/{payment_id}/confirm -> the app calls this when
     checkout closes.
  3. POST /payments/cashfree/webhook -> Cashfree's signed server-to-server event.
  4. sync_open() -> a job every 10 minutes, for when neither 2 nor 3 arrived.

2, 3 and 4 only say "look at this payment": the result always comes from asking
Cashfree for the order, never from the app or the webhook body. They can arrive
in any order and more than once; the credit has one idempotency key per
payment, so the wallet is credited once. A payment that looked failed is still
credited if Cashfree later reports it paid (slow UPI).

Refunds (admin) take the money out of the wallet first and then ask Cashfree to
return it to the customer's bank / UPI / card. If Cashfree refuses, the wallet
gets it back. Each refund is kept in gateway_response["refunds"].

No database lock is held while Cashfree is being called.
"""

import base64
import hashlib
import hmac
import json
import logging
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import func, null, or_
from sqlalchemy.orm import Session

from app.core.audit import business_event, record_audit, security_event
from app.core.clock import now_utc
from app.core.config import (
    CASHFREE_API_VERSION,
    CASHFREE_APP_ID,
    CASHFREE_ENV,
    CASHFREE_NOTIFY_URL,
    CASHFREE_SECRET_KEY,
    PAYMENT_GATEWAY,
)
from app.core.errors import DomainError
from app.domain import ledger, notify
from app.domain.pricing import ZERO, money
from app.models.payment_model import Payment
from app.models.user_model import User
from app.services.wallet_service import credit_payment

logger = logging.getLogger("app.cashfree")
HOSTS = {"sandbox": "https://sandbox.cashfree.com/pg", "production": "https://api.cashfree.com/pg"}
_transport = None  # tests inject an httpx.MockTransport

ORDER_TTL_MINUTES = 30
# what the customer picked in the app -> the methods Cashfree checkout offers
CHECKOUT_METHODS = {"upi": "upi", "card": "cc,dc", "netbanking": "nb"}
# Cashfree payment_group -> our payment method
METHOD_OF_GROUP = {
    "upi": "upi", "credit_card": "card", "debit_card": "card", "prepaid_card": "card", "net_banking": "netbanking",
}
ORDER_CLOSED = ("EXPIRED", "TERMINATED")
ATTEMPT_FAILED = ("FAILED", "USER_DROPPED", "CANCELLED", "VOID")
REFUND_REFUSED = ("CANCELLED", "REJECTED")


class GatewayUnavailable(DomainError):
    """Cashfree did not give a usable answer: nothing is known, try again later."""

    def __init__(self):
        super().__init__("The payment service is not responding. Please try again.", 502, code="GATEWAY_ERROR")


def _enabled() -> None:
    if PAYMENT_GATEWAY != "cashfree":
        raise DomainError("Online payment is not available yet", 503, code="GATEWAY_DISABLED")


def _call(method: str, path: str, body: dict | None = None, idempotency_key: str | None = None) -> tuple[int, object]:
    """(status, JSON). Raises GatewayUnavailable on timeouts, 5xx, 429 and refused credentials."""
    headers = {
        "x-client-id": CASHFREE_APP_ID or "",
        "x-client-secret": CASHFREE_SECRET_KEY or "",
        "x-api-version": CASHFREE_API_VERSION,
    }
    if idempotency_key:
        headers["x-idempotency-key"] = idempotency_key
    # IPv4 only: networks with broken IPv6 routes time out otherwise. `retries` covers only
    # connections that never opened, so a request is never sent twice by it.
    transport = _transport or httpx.HTTPTransport(local_address="0.0.0.0", retries=1)
    try:
        with httpx.Client(timeout=15, transport=transport) as client:
            r = client.request(method, HOSTS[CASHFREE_ENV] + path, headers=headers, json=body)
        data = r.json()
    except (httpx.HTTPError, ValueError):
        logger.warning("cashfree %s %s: no usable answer", method, path)
        raise GatewayUnavailable() from None
    if r.status_code >= 400:
        detail = data if isinstance(data, dict) else {}
        logger.warning("cashfree %s %s: %s %s %s", method, path, r.status_code, detail.get("code"), detail.get("message"))
    if r.status_code >= 500 or r.status_code in (401, 403, 429):
        raise GatewayUnavailable()
    return r.status_code, data


def _amount(value) -> Decimal | None:
    try:
        return money(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _lock(db: Session, payment_id) -> Payment:
    return (
        db.query(Payment).filter(Payment.payment_id == payment_id)
        .populate_existing().with_for_update().one()
    )


def _remember(payment: Payment, **values) -> None:
    # a new dict, so SQLAlchemy sees the JSONB change
    payment.gateway_response = {**(payment.gateway_response or {}), **values}


# ── Paying ────────────────────────────────────────────────────

def _look_up(order_id: str) -> tuple[dict | None, list[dict]]:
    """The order and its payment attempts, as Cashfree has them now (None: no such order)."""
    status, order = _call("GET", f"/orders/{order_id}")
    if status == 404:
        return None, []
    if status >= 400 or not isinstance(order, dict):
        raise GatewayUnavailable()
    status, attempts = _call("GET", f"/orders/{order_id}/payments")
    if status >= 400 or not isinstance(attempts, list):
        raise GatewayUnavailable()
    return order, attempts


def _apply(db: Session, payment_id, order: dict | None, attempts: list[dict], source: str) -> str:
    """Bring our row in line with Cashfree. Returns completed | pending | failed | cancelled."""
    payment = _lock(db, payment_id)
    if payment.status not in ("pending", "failed"):
        return "completed"

    if order is None:
        payment.status = "failed"
        payment.failure_reason = payment.failure_reason or "The order does not exist at Cashfree"
        _remember(payment, order_status="NOT_FOUND")
        return "failed"

    order_status = order.get("order_status")
    if order_status == "PAID":
        paid = next((a for a in attempts if a.get("payment_status") == "SUCCESS"), None)
        if paid is None:
            return "pending"  # the attempt is not listed yet; asked again later
        if (
            order.get("order_id") != payment.gateway_order_id
            or order.get("order_currency") != "INR"
            or _amount(order.get("order_amount")) != money(payment.amount)
        ):
            security_event("payment.amount_mismatch", payment_id=payment.payment_id)
            raise DomainError("Payment could not be verified", 409, code="AMOUNT_MISMATCH")
        payment.status = "completed"
        payment.failure_reason = None
        payment.gateway_txn_id = str(paid.get("cf_payment_id"))
        payment.paid_at = now_utc()
        payment.method = METHOD_OF_GROUP.get(paid.get("payment_group"), payment.method)
        _remember(
            payment, order_status=order_status, payment_group=paid.get("payment_group"),
            bank_reference=paid.get("bank_reference"),
        )
        credit_payment(db, payment, "Wallet top-up")
        notify.customer(
            db, payment.user_reference_id, "wallet", "Money added",
            f"Rs {payment.amount} was added to your wallet.", {"payment_id": str(payment.payment_id)},
        )
        business_event("wallet.topup", user_id=payment.user_reference_id, amount=payment.amount,
                       payment_id=payment.payment_id, gateway="cashfree", source=source)
        return "completed"

    _remember(payment, order_status=order_status)
    states = {a.get("payment_status") for a in attempts}
    if states & {"PENDING", "SUCCESS"}:
        return "pending"  # the bank has not decided yet
    if order_status not in ORDER_CLOSED:
        if not attempts:
            return "cancelled"  # checkout was closed before paying; the order stays open until it expires
        if states - set(ATTEMPT_FAILED):
            return "pending"
    payment.status = "failed"
    message = next((a.get("payment_message") for a in attempts if a.get("payment_message")), None)
    payment.failure_reason = (message or ("Not paid in time" if order_status in ORDER_CLOSED else "Payment failed"))[:255]
    return "failed"


def _sync(db: Session, payment: Payment, source: str) -> str:
    payment_id, order_id = payment.payment_id, payment.gateway_order_id
    if payment.status not in ("pending", "failed"):
        return "completed"
    db.commit()  # end the read transaction: nothing is held during the HTTP calls
    order, attempts = _look_up(order_id)
    outcome = _apply(db, payment_id, order, attempts, source)
    db.commit()
    return outcome


# ── Refunds ───────────────────────────────────────────────────

def _refunds(payment: Payment) -> list[dict]:
    return list((payment.gateway_response or {}).get("refunds") or [])


def _ask_refund(order_id: str, refund: dict) -> dict:
    """Cashfree's refund: read it, or create it if it does not exist yet."""
    path = f"/orders/{order_id}/refunds"
    status, data = _call("GET", f"{path}/{refund['refund_id']}")
    if status < 400 and isinstance(data, dict):
        return data
    status, data = _call(
        "POST", path,
        {"refund_id": refund["refund_id"], "refund_amount": float(refund["amount"]), "refund_note": "Wallet top-up refund"},
        # the same refund always sends the same key, so a retry can never refund twice
        idempotency_key=str(uuid.uuid5(uuid.NAMESPACE_URL, refund["refund_id"])),
    )
    if not isinstance(data, dict) or status == 409:  # 409: it exists after all; read on the next sync
        raise GatewayUnavailable()
    if status < 400:
        return data
    return {"refund_status": "REJECTED", "status_description": data.get("message")}


def _settle_refund(db: Session, payment_id, refund_id: str, answer: dict) -> str:
    """Record Cashfree's answer; a refused refund goes back into the wallet, once."""
    payment = _lock(db, payment_id)
    refunds = _refunds(payment)
    refund = next(r for r in refunds if r["refund_id"] == refund_id)
    if refund["status"] != "pending":
        return refund["status"]
    state = (answer.get("refund_status") or "").upper()
    if state == "SUCCESS":
        new = "completed"
    elif state in REFUND_REFUSED:
        new = "failed"
    else:
        return "pending"

    updated = {**refund, "status": new, "message": (answer.get("status_description") or "")[:255] or None}
    _remember(payment, refunds=[updated if r["refund_id"] == refund_id else r for r in refunds])
    if new == "failed":
        amount = money(refund["amount"])
        left = money(payment.refund_amount) - amount
        payment.refund_amount = left if left > ZERO else None
        payment.status = "partially_refunded" if left > ZERO else "completed"
        if left <= ZERO:
            payment.refunded_at = None
        ledger.post_customer(
            db, payment.user_reference_id, type="credit", amount=amount, reason="refund",
            idempotency_key=f"gateway_refund_failed:{refund_id}",
            reference_type="payment", reference_id=payment.payment_id,
            description="Refund to your bank could not be made; money returned to your wallet",
        )
        notify.customer(
            db, payment.user_reference_id, "payment_refund", "Refund returned to your wallet",
            f"Rs {amount} could not be sent to your bank, so it is back in your wallet.",
            {"payment_id": str(payment.payment_id)},
        )
    business_event(f"payment.refund_{new}", payment_id=payment.payment_id, refund_id=refund_id, amount=refund["amount"])
    return new


def _sync_refunds(db: Session, payment: Payment) -> None:
    payment_id, order_id = payment.payment_id, payment.gateway_order_id
    open_refunds = [r for r in _refunds(payment) if r["status"] == "pending"]
    db.commit()
    for refund in open_refunds:
        answer = _ask_refund(order_id, refund)
        _settle_refund(db, payment_id, refund["refund_id"], answer)
        db.commit()


class CashfreeService:

    @staticmethod
    def create_order(db: Session, user_id: str, amount, method: str | None = None) -> dict:
        _enabled()
        user = db.query(User).filter(User.user_id == user_id).first()
        if user is None or not user.phone:
            raise DomainError("Add a mobile number to your profile to pay online", 400)
        payment_id = uuid.uuid4()
        order_id = str(payment_id)
        amount = money(amount)
        customer = {"customer_id": uuid.UUID(str(user_id)).hex, "customer_phone": user.phone[-10:]}
        db.add(Payment(
            payment_id=payment_id, user_reference_id=user_id, purpose="wallet_topup", amount=amount, currency="INR",
            method=method or "online", status="pending", gateway="cashfree", gateway_order_id=order_id,
            gateway_response={"environment": CASHFREE_ENV},
            paid_at=null(),  # the column defaults to now()
        ))
        db.commit()  # saved before Cashfree knows the order, so no payment can ever be without a row

        meta = {}
        if CASHFREE_NOTIFY_URL:
            meta["notify_url"] = CASHFREE_NOTIFY_URL
        if method:
            meta["payment_methods"] = CHECKOUT_METHODS[method]
        order: object = None
        error: DomainError | None = None
        try:
            status, order = _call("POST", "/orders", {
                "order_id": order_id,
                "order_amount": float(amount),
                "order_currency": "INR",
                "customer_details": customer,
                "order_meta": meta,
                "order_expiry_time": (now_utc() + timedelta(minutes=ORDER_TTL_MINUTES)).isoformat(timespec="seconds"),
                "order_note": "Orleeno wallet top-up",
            }, idempotency_key=order_id)
            if status >= 400 or not isinstance(order, dict) or not order.get("payment_session_id"):
                error = DomainError("Payment could not be started. Please try again.", 502, code="GATEWAY_ERROR")
        except GatewayUnavailable as e:
            error = e
        if error:
            row = _lock(db, payment_id)
            row.status = "failed"
            row.failure_reason = "The payment could not be started"
            db.commit()
            raise error
        return {
            "success": True,
            "gateway": "cashfree",
            "payment_id": payment_id,
            "order_id": order_id,
            "payment_session_id": order["payment_session_id"],
            "environment": CASHFREE_ENV,
            "amount": amount,
            "currency": "INR",
        }

    @staticmethod
    def confirm(db: Session, user_id: str, payment_id) -> dict:
        _enabled()
        payment = db.query(Payment).filter(
            Payment.payment_id == payment_id, Payment.user_reference_id == user_id, Payment.gateway == "cashfree",
        ).first()
        if payment is None:
            raise DomainError("Payment not found", 404)
        outcome = _sync(db, payment, "app")
        db.refresh(payment)
        return {
            "success": True, "status": outcome, "payment_id": payment.payment_id, "amount": payment.amount,
            "failure_reason": payment.failure_reason if outcome == "failed" else None,
        }

    @staticmethod
    def webhook(db: Session, raw_body: bytes, signature: str | None, timestamp: str | None) -> dict:
        if PAYMENT_GATEWAY != "cashfree":
            raise DomainError("Not found", 404)
        expected = base64.b64encode(
            hmac.new((CASHFREE_SECRET_KEY or "").encode(), (timestamp or "").encode() + raw_body, hashlib.sha256).digest()
        )
        if not (CASHFREE_SECRET_KEY and signature and timestamp) or not hmac.compare_digest(expected, signature.encode()):
            security_event("payment.webhook_bad_signature")
            raise DomainError("Invalid signature", 400)
        try:
            data = json.loads(raw_body).get("data") or {}
            order_id = next(
                (data[k]["order_id"] for k in ("order", "refund", "payment")
                 if isinstance(data.get(k), dict) and data[k].get("order_id")), None,
            )
        except (ValueError, AttributeError):
            raise DomainError("Invalid body", 400) from None
        payment = db.query(Payment).filter(
            Payment.gateway == "cashfree", Payment.gateway_order_id == str(order_id),
        ).first() if order_id else None
        if payment is None:
            return {"success": True, "ignored": True}  # not ours (e.g. the dashboard's test event); 2xx stops retries
        # Cashfree unreachable -> 502, and Cashfree sends the event again
        CashfreeService.sync_payment(db, payment, "webhook")
        return {"success": True}

    @staticmethod
    def sync_payment(db: Session, payment: Payment, source: str) -> None:
        _enabled()
        _sync(db, payment, source)
        _sync_refunds(db, payment)
        db.refresh(payment)

    @staticmethod
    def refund(db: Session, payment_id, amount, reason: str, admin_id: str, ip: str | None = None) -> dict:
        _enabled()
        payment = _lock(db, payment_id)
        if payment.status not in ("completed", "partially_refunded"):
            raise DomainError(f"This payment is '{payment.status}' and cannot be refunded")
        refunds = _refunds(payment)
        if any(r["status"] == "pending" for r in refunds):
            raise DomainError("A refund of this payment is still being processed", 409, code="REFUND_PENDING")
        already = money(payment.refund_amount)
        remaining = money(payment.amount) - already
        amount = money(amount) if amount is not None else remaining
        if amount <= ZERO or amount > remaining:
            raise DomainError(f"At most Rs {remaining} of this payment can still be refunded")

        before = {"status": payment.status, "refund_amount": payment.refund_amount}
        refund = {"refund_id": f"{payment.payment_id.hex}r{len(refunds) + 1}", "amount": str(amount), "status": "pending"}
        # out of the wallet first (never below 0), so the same money cannot be spent and refunded
        txn = ledger.post_customer(
            db, payment.user_reference_id, type="debit", amount=amount, reason="refund",
            idempotency_key=f"gateway_refund:{refund['refund_id']}",
            reference_type="payment", reference_id=payment.payment_id, description=reason, created_by=admin_id,
        )
        balance_after = txn.balance_after
        payment.refund_amount = already + amount
        payment.status = "refunded" if payment.refund_amount >= money(payment.amount) else "partially_refunded"
        payment.refunded_at = now_utc()
        _remember(payment, refunds=[*refunds, refund])
        record_audit(
            db, table="subscription.payments", record_id=payment.payment_id, old=before,
            new={"status": payment.status, "refund_amount": payment.refund_amount, "reason": reason,
                 "refund_id": refund["refund_id"]},
            actor_id=admin_id, actor_type="admin", ip=ip,
        )
        user_id, order_id = payment.user_reference_id, payment.gateway_order_id
        db.commit()

        state, answer = "pending", {}
        try:
            answer = _ask_refund(order_id, refund)
            state = _settle_refund(db, payment_id, refund["refund_id"], answer)
            db.commit()
        except GatewayUnavailable:
            pass  # unknown: stays pending, the job asks again with the same refund id
        if state == "failed":
            raise DomainError(
                f"Cashfree refused the refund: {answer.get('status_description') or 'no reason given'}. "
                "The money is back in the customer's wallet.", 400, code="REFUND_REFUSED",
            )
        notify.customer(
            db, user_id, "payment_refund", "Refund on its way",
            f"Rs {amount} from your wallet top-up is being returned to the account you paid from. {reason}",
            {"payment_id": str(payment_id)},
        )
        db.commit()
        db.refresh(payment)
        business_event("payment.refund_requested", payment_id=payment_id, amount=amount, admin_id=admin_id)
        return {
            "success": True,
            "message": f"Rs {amount} refunded through Cashfree" if state == "completed"
            else f"Refund of Rs {amount} started; Cashfree is processing it",
            "refund_amount": amount,
            "balance_after": balance_after,
            "payment_status": payment.status,
            "refund_status": state,
        }


def sync_open(db: Session, min_age_minutes: int = 3, limit: int = 50) -> dict:
    """Ask Cashfree about unfinished payments and refunds (each commits on its own)."""
    if PAYMENT_GATEWAY != "cashfree":
        return {"checked": 0}
    db.commit()  # now() below is the start of the transaction: start a new one
    response = Payment.gateway_response
    closed = (*ORDER_CLOSED, "NOT_FOUND")
    ids = [r[0] for r in (
        db.query(Payment.payment_id)
        .filter(Payment.gateway == "cashfree")
        .filter(or_(
            Payment.status == "pending",
            # a failed attempt can still be paid while its order is open
            (Payment.status == "failed") & func.coalesce(response["order_status"].astext, "").notin_(closed),
            response.contains({"refunds": [{"status": "pending"}]}),
        ))
        .filter(Payment.created_at <= func.now() - timedelta(minutes=min_age_minutes))
        .order_by(Payment.updated_at)
        .limit(limit)
    )]
    db.commit()
    errors = 0
    for payment_id in ids:
        try:
            payment = db.query(Payment).filter(Payment.payment_id == payment_id).one()
            CashfreeService.sync_payment(db, payment, "job")
        except Exception as e:
            db.rollback()
            errors += 1
            if not isinstance(e, DomainError):
                logger.exception("cashfree sync of payment %s failed", payment_id)
        # to the back of the queue, so a stuck payment never blocks the others
        db.query(Payment).filter(Payment.payment_id == payment_id).update(
            {"updated_at": func.now()}, synchronize_session=False)
        db.commit()
    return {"checked": len(ids), "errors": errors}
