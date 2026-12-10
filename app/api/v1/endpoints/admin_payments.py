from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.rate_limit import client_ip
from app.schemas.admin_schema import AdminReverseTopupRequest
from app.dependencies.auth_dependency import get_current_admin, require_super_admin
from app.schemas.payment_schema import PaymentListResponse, PaymentResponse
from app.services.admin_payment_service import AdminPaymentService

router = APIRouter()


@router.get(
    "",
    response_model=PaymentListResponse,
    summary="List All Payments",
    description=(
        "**Fetch a paginated list of all payments across the platform.**\n\n"
        "Filter by `status` (`pending`, `completed`, `failed`, `refunded`) and/or "
        "`method` (`upi`, `card`, `netbanking`, `online`, `internal_wallet`, `wallet`, `cash`).\n\n"
        "**When to call:** On the admin payments / financial reconciliation screen."
    )
)
def list_payments(
    status: Optional[str] = Query(None),
    method: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current=Depends(get_current_admin)
):
    return AdminPaymentService.list_payments(db, status=status, method=method, page=page, limit=limit)


@router.get(
    "/{payment_id}",
    response_model=PaymentResponse,
    summary="Get Payment Detail",
    description=(
        "**Fetch full details of a specific payment, including gateway response data.**\n\n"
        "Use `payment_id` from the payments list."
    )
)
def get_payment(
    payment_id: UUID,
    db: Session = Depends(get_db),
    current=Depends(get_current_admin)
):
    return AdminPaymentService.get_payment(db, payment_id)


@router.post(
    "/{payment_id}/sync",
    response_model=PaymentResponse,
    summary="Check a Payment with Cashfree",
    description=(
        "Asks Cashfree for the current state of this payment and its refunds and updates it; a paid top-up that "
        "was never credited is credited (once). Also happens automatically every 10 minutes. **super_admin**."
    ),
)
def sync_payment(payment_id: UUID, db: Session = Depends(get_db), current=Depends(require_super_admin)):
    return AdminPaymentService.sync_payment(db, payment_id)


@router.put(
    "/{payment_id}/refund",
    summary="Refund a Wallet Top-up",
    description=(
        "The amount (default: everything not yet refunded) is debited from the customer's wallet, which must still "
        "hold it. A Cashfree payment is also returned to the bank / UPI / card it was paid from; `refund_status` is "
        "`pending` until Cashfree has done it, and a refused refund goes back into the wallet. An internal top-up is "
        "only reversed. `reason` is required; audited. **super_admin**."
    )
)
def refund_payment(
    payment_id: UUID,
    payload: AdminReverseTopupRequest,
    request: Request,
    db: Session = Depends(get_db),
    current=Depends(require_super_admin)
):
    return AdminPaymentService.reverse_topup(db, payment_id, payload, current["admin_id"], client_ip(request))
