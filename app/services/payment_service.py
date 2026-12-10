from sqlalchemy.orm import Session

from app.repositories.payment_repository import PaymentRepository
from app.core.errors import DomainError


class PaymentService:
    """
    Read access to the customer's payment records.

    Paying is under /user/wallet/topup (cashfree_service, razorpay_service).
    """

    @staticmethod
    def list_my_payments(db: Session, user_id: str):
        payments = PaymentRepository.get_all_by_user(db, user_id)
        return {"success": True, "total": len(payments), "payments": payments}

    @staticmethod
    def get_payment(db: Session, user_id: str, payment_id):
        payment = PaymentRepository.get_by_id_and_user(db, payment_id, user_id)
        if not payment:
            raise DomainError("Payment not found", 404)
        return payment
