"""Payment gateway integration (Razorpay)."""

import hashlib
import hmac
import os
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.db import get_db
from app.deps import get_current_user, get_current_user_optional
from app.domain.receipts import send_payment_confirmation_and_certificate
from app.domain.visibility import public_campaign
from app.models import Campaign, Payment, RecurringDonation, User
from app.schemas import (
    PaymentInitiateIn, PaymentInitiateOut, PaymentOut, PaymentVerifyIn,
    RecurringDonationIn, RecurringDonationOut, PaymentWebhookIn
)

router = APIRouter(prefix="/payments", tags=["payments"])

# Razorpay configuration
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")
# The secret set on the webhook in the Razorpay dashboard (not the API key secret).
# Unset means no gateway delivers webhooks to this deployment, so the webhook is refused.
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET")


async def _require_razorpay_webhook_signature(
    request: Request,
    x_razorpay_signature: str | None = Header(default=None),
) -> None:
    """Accept a webhook only if Razorpay signed it.

    Razorpay sends X-Razorpay-Signature: the hex HMAC-SHA256 of the raw request body,
    keyed with the webhook secret. FastAPI caches the body it parses into the payload,
    so the bytes checked here are the bytes the handler acts on.
    """
    if not RAZORPAY_WEBHOOK_SECRET:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Payment webhooks are not configured")
    if not x_razorpay_signature:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing webhook signature")
    body = await request.body()
    expected = hmac.new(RAZORPAY_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    # Compare bytes: header values arrive latin-1 decoded, and compare_digest rejects non-ASCII str.
    if not hmac.compare_digest(expected.encode("ascii"), x_razorpay_signature.encode("latin-1")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid webhook signature")



def _verify_razorpay_signature(order_id: str, payment_id: str, signature: str) -> bool:
    """Verify Razorpay webhook/payment signature.

    With no gateway secret configured, this deployment is running in mock-payment mode
    (the project's current, deliberate state -- real gateway integration is a later,
    separate decision): there is no real signature to check, so any payment the
    frontend reports as completed is accepted.
    """
    if not RAZORPAY_KEY_SECRET:
        return True

    message = f"{order_id}|{payment_id}"
    expected_signature = hmac.new(
        RAZORPAY_KEY_SECRET.encode(),
        message.encode(),
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(expected_signature.encode("ascii"), signature.encode("utf-8"))


def _count_completed_payment(db: Session, payment: Payment) -> Campaign | None:
    """Add a completed payment to its campaign's public totals.

    The increment is done in SQL (amount_raised = amount_raised + x), not read-modify-write
    in Python, so two payments completing at once cannot lose one of the additions.
    """
    campaign = db.get(Campaign, payment.campaign_id)
    if campaign is not None:
        campaign.donation_count = Campaign.donation_count + 1
        campaign.amount_raised = Campaign.amount_raised + payment.amount_minor
        db.flush()
    return campaign


def _payment_for_viewer_or_404(db: Session, payment_id: str, viewer: User) -> Payment:
    """The payment, if the viewer is its signed-in donor or a platform admin; otherwise 404."""
    payment = db.get(Payment, payment_id)
    is_donor = payment is not None and payment.donor_user_id is not None and payment.donor_user_id == viewer.id
    if payment is None or not (is_donor or viewer.is_platform_admin):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")
    return payment


@router.post("/initiate", response_model=PaymentInitiateOut, status_code=status.HTTP_201_CREATED)
def initiate_payment(
    payload: PaymentInitiateIn,
    actor: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
) -> PaymentInitiateOut:
    """Initiate a payment for a donation.

    Returns Razorpay order ID and payment details for frontend to complete payment.
    """
    # Only a campaign the public may see takes money: LIVE, from a verified, published NGO.
    # Anything else is the same 404 as an unknown campaign.
    campaign = public_campaign(db, payload.campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")

    # Validate amount
    if payload.amount_minor < 10000:  # Minimum ₹100
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Minimum donation is ₹100")

    # Create payment record in DB with INITIATED status
    payment = Payment(
        campaign_id=payload.campaign_id,
        donor_user_id=actor.id if actor else None,
        donor_name=payload.donor_name,
        donor_email=payload.donor_email,
        amount_minor=payload.amount_minor,
        currency="INR",
        status="INITIATED",
        is_recurring=payload.is_recurring,
        recurring_plan_id=payload.recurring_frequency if payload.is_recurring else None,
    )
    db.add(payment)
    db.flush()

    # In production, would create order with Razorpay API
    # For now, we'll use payment ID as order ID
    order_id = f"order_{payment.id}"

    payment.gateway_order_id = order_id

    # Audit is staged in the same transaction as the payment, then committed together.
    record_audit(
        db,
        action="payment.initiated",
        resource_type="payment",
        resource_id=payment.id,
        actor_user_id=actor.id if actor else None,
        org_id=campaign.ngo_id,
        details={
            "amount": payload.amount_minor,
            "donor_email": payload.donor_email,
            "is_recurring": payload.is_recurring,
        },
    )
    db.commit()

    return PaymentInitiateOut(
        payment_id=payment.id,
        order_id=order_id,
        amount_minor=payload.amount_minor,
        currency="INR",
        customer_name=payload.donor_name,
        customer_email=payload.donor_email,
        key_id=RAZORPAY_KEY_ID or "test_key",
    )


@router.post("/verify", response_model=PaymentOut)
def verify_payment(
    payload: PaymentVerifyIn,
    actor: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
) -> PaymentOut:
    """Verify and complete a payment after Razorpay confirmation."""
    # Locked, so this and a gateway webhook for the same payment cannot both complete it
    # and count it twice: the second waits, then sees it is no longer INITIATED.
    payment = db.get(Payment, payload.payment_id, with_for_update=True)
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")

    if payment.status != "INITIATED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Payment already processed")

    # Verify signature
    if not _verify_razorpay_signature(payload.order_id, payload.payment_id, payload.signature):
        payment.status = "FAILED"
        payment.error_message = "Signature verification failed"
        db.commit()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Payment verification failed")

    # Update payment status
    payment.status = "COMPLETED"
    payment.gateway_payment_id = payload.payment_id
    payment.gateway_signature = payload.signature
    payment.completed_at = datetime.now(UTC)

    campaign = _count_completed_payment(db, payment)

    # Audit is staged in the same transaction as the payment, then committed together.
    record_audit(
        db,
        action="payment.verified",
        resource_type="payment",
        resource_id=payment.id,
        actor_user_id=actor.id if actor else None,
        org_id=campaign.ngo_id if campaign else None,
        details={
            "amount": payment.amount_minor,
            "gateway_payment_id": payload.payment_id,
        },
    )
    db.commit()

    # A separate, self-committing step: the payment is already durably COMPLETED above,
    # so a failure sending the confirmation/certificate email must not roll that back.
    send_payment_confirmation_and_certificate(db, payment)

    return PaymentOut(
        id=payment.id,
        campaign_id=payment.campaign_id,
        donor_name=payment.donor_name,
        donor_email=payment.donor_email,
        amount_minor=payment.amount_minor,
        currency=payment.currency,
        status=payment.status,
        payment_method=payment.payment_method,
        gateway_order_id=payment.gateway_order_id,
        gateway_payment_id=payment.gateway_payment_id,
        is_recurring=payment.is_recurring,
        created_at=payment.created_at,
        completed_at=payment.completed_at,
    )


# subscription event -> (new status, timestamp column set, audit action)
_SUBSCRIPTION_EVENTS = {
    "subscription.activated": ("ACTIVE", "activated_at", "recurring_donation.activated_by_gateway"),
    "subscription.paused": ("PAUSED", "paused_at", "recurring_donation.paused_by_gateway"),
    "subscription.cancelled": ("CANCELLED", "cancelled_at", "recurring_donation.cancelled_by_gateway"),
}


def _record_webhook_audit(
    db: Session,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    org_id: str | None,
    event: str,
    details: dict,
) -> None:
    """Stage the audit row for a webhook-driven change; the caller commits it with the change.

    There is no user behind a webhook, so actor_user_id is None and the source is recorded
    in details, which the audit hash chain covers.
    """
    record_audit(
        db,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        actor_user_id=None,
        org_id=org_id,
        details={"source": "razorpay_webhook", "event": event, **details},
    )


@router.post("/webhook", dependencies=[Depends(_require_razorpay_webhook_signature)])
def payment_webhook(
    payload: PaymentWebhookIn,
    db: Session = Depends(get_db),
) -> dict:
    """Handle Razorpay webhook events. Only signed deliveries reach this body.

    Every state change is audited in the same transaction as the change itself.
    Events that change nothing (unknown order, already-completed payment) write no audit row.
    """
    event = payload.event

    if event == "payment.authorized":
        # Payment authorized event
        order_id = payload.payload.get("order_id", {}).get("id")
        payment_id = payload.payload.get("payment_id", {}).get("id")

        # Find and update payment
        payment = db.scalar(
            select(Payment).where(Payment.gateway_order_id == order_id).with_for_update()
        )

        if payment and payment.status != "COMPLETED":
            previous_status = payment.status
            payment.status = "COMPLETED"
            payment.gateway_payment_id = payment_id
            payment.completed_at = datetime.now(UTC)

            campaign = _count_completed_payment(db, payment)

            _record_webhook_audit(
                db,
                action="payment.authorized_by_gateway",
                resource_type="payment",
                resource_id=payment.id,
                org_id=campaign.ngo_id if campaign else None,
                event=event,
                details={
                    "amount": payment.amount_minor,
                    "gateway_payment_id": payment_id,
                    "previous_status": previous_status,
                },
            )
            db.commit()
            send_payment_confirmation_and_certificate(db, payment)

    elif event == "payment.failed":
        # Payment failed event
        order_id = payload.payload.get("order_id", {}).get("id")
        error = payload.payload.get("error", {})

        payment = db.scalar(
            select(Payment).where(Payment.gateway_order_id == order_id).with_for_update()
        )

        # A completed payment stays completed: a late or replayed failure must not undo it,
        # since a later payment.authorized would then credit the campaign a second time.
        if payment and payment.status != "COMPLETED":
            previous_status = payment.status
            payment.status = "FAILED"
            payment.error_message = error.get("description", "Payment failed")

            campaign = db.get(Campaign, payment.campaign_id)
            _record_webhook_audit(
                db,
                action="payment.failed_by_gateway",
                resource_type="payment",
                resource_id=payment.id,
                org_id=campaign.ngo_id if campaign else None,
                event=event,
                details={
                    "amount": payment.amount_minor,
                    "previous_status": previous_status,
                    "error": payment.error_message,
                },
            )
            db.commit()

    elif event in _SUBSCRIPTION_EVENTS:
        new_status, timestamp_column, action = _SUBSCRIPTION_EVENTS[event]
        subscription_id = payload.payload.get("subscription", {}).get("id")
        recurring = db.query(RecurringDonation).filter(
            RecurringDonation.gateway_subscription_id == subscription_id
        ).first()

        if recurring:
            previous_status = recurring.status
            recurring.status = new_status
            setattr(recurring, timestamp_column, datetime.now(UTC))

            campaign = db.get(Campaign, recurring.campaign_id)
            _record_webhook_audit(
                db,
                action=action,
                resource_type="recurring_donation",
                resource_id=recurring.id,
                org_id=campaign.ngo_id if campaign else None,
                event=event,
                details={
                    "gateway_subscription_id": subscription_id,
                    "previous_status": previous_status,
                },
            )
            db.commit()

    return {"status": "received"}


@router.get("/donation/{payment_id}", response_model=PaymentOut)
def get_payment(
    payment_id: str,
    viewer: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PaymentOut:
    """A payment's details, including the donor's name and email.

    Only the payment's signed-in donor or a platform admin may read it; anyone else, signed
    in or not, gets the same 404 as an unknown payment.
    """
    payment = _payment_for_viewer_or_404(db, payment_id, viewer)

    return PaymentOut(
        id=payment.id,
        campaign_id=payment.campaign_id,
        donor_name=payment.donor_name,
        donor_email=payment.donor_email,
        amount_minor=payment.amount_minor,
        currency=payment.currency,
        status=payment.status,
        payment_method=payment.payment_method,
        gateway_order_id=payment.gateway_order_id,
        gateway_payment_id=payment.gateway_payment_id,
        is_recurring=payment.is_recurring,
        created_at=payment.created_at,
        completed_at=payment.completed_at,
    )


@router.post("/recurring/create", response_model=RecurringDonationOut, status_code=status.HTTP_201_CREATED)
def create_recurring_donation(
    payload: RecurringDonationIn,
    actor: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
) -> RecurringDonationOut:
    """Create a recurring donation subscription."""
    # Same gate as a one-off payment: only a campaign the public may see.
    campaign = public_campaign(db, payload.campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")

    # Validate amount
    if payload.amount_minor < 10000:  # Minimum ₹100
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Minimum donation is ₹100")

    # Calculate next billing date based on frequency
    today = datetime.now(UTC).date()
    if payload.frequency == "MONTHLY":
        next_billing = today + timedelta(days=30)
    elif payload.frequency == "QUARTERLY":
        next_billing = today + timedelta(days=90)
    else:  # YEARLY
        next_billing = today + timedelta(days=365)

    # Create recurring donation record
    recurring = RecurringDonation(
        campaign_id=payload.campaign_id,
        # Links the subscription to the signed-in donor, who alone may pause, resume or cancel it.
        donor_user_id=actor.id if actor else None,
        donor_name=payload.donor_name,
        donor_email=payload.donor_email,
        amount_minor=payload.amount_minor,
        currency="INR",
        frequency=payload.frequency,
        gateway_subscription_id=f"sub_{recurring.id if 'recurring' in locals() else 'new'}",
        status="ACTIVE",
        next_billing_date=next_billing,
    )
    db.add(recurring)
    db.flush()

    # Update subscription ID with actual record ID
    recurring.gateway_subscription_id = f"sub_{recurring.id}"

    # Audit is staged in the same transaction as the subscription, then committed together.
    record_audit(
        db,
        action="recurring_donation.created",
        resource_type="recurring_donation",
        resource_id=recurring.id,
        actor_user_id=actor.id if actor else None,
        org_id=campaign.ngo_id,
        details={
            "amount": payload.amount_minor,
            "frequency": payload.frequency,
            "donor_email": payload.donor_email,
        },
    )
    db.commit()

    return RecurringDonationOut(
        id=recurring.id,
        campaign_id=recurring.campaign_id,
        donor_name=recurring.donor_name,
        donor_email=recurring.donor_email,
        amount_minor=recurring.amount_minor,
        currency=recurring.currency,
        frequency=recurring.frequency,
        status=recurring.status,
        next_billing_date=recurring.next_billing_date.isoformat(),
        total_payments=recurring.total_payments,
        total_amount_paid=recurring.total_amount_paid,
        created_at=recurring.created_at,
    )


def _manageable_recurring_or_404(db: Session, recurring_id: str, actor: User) -> RecurringDonation:
    """Load a recurring donation the actor may change, or 404.

    Only the donor who set it up (donor_user_id) may change it, plus platform admins: the
    support path for subscriptions created without an account, which have no donor_user_id.
    Email is not proof of ownership (it is unverified), so it is never matched. Anyone else
    gets the same 404 as for an unknown id, so ids reveal nothing.
    """
    recurring = db.get(RecurringDonation, recurring_id)
    is_donor = recurring is not None and recurring.donor_user_id is not None and recurring.donor_user_id == actor.id
    if recurring is None or not (is_donor or actor.is_platform_admin):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recurring donation not found")
    return recurring


@router.post("/recurring/{recurring_id}/pause")
def pause_recurring_donation(
    recurring_id: str,
    actor: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RecurringDonationOut:
    """Pause a recurring donation. Donor or platform admin only."""
    recurring = _manageable_recurring_or_404(db, recurring_id, actor)

    if recurring.status != "ACTIVE":
        raise HTTPException(status.HTTP_409_CONFLICT, "Recurring donation is not active")

    recurring.status = "PAUSED"
    recurring.paused_at = datetime.now(UTC)
    campaign = db.get(Campaign, recurring.campaign_id)

    # Audit is staged in the same transaction as the pause, then committed together.
    record_audit(
        db,
        action="recurring_donation.paused",
        resource_type="recurring_donation",
        resource_id=recurring.id,
        actor_user_id=actor.id,
        org_id=campaign.ngo_id if campaign else None,
        details={"subscription_id": recurring.gateway_subscription_id},
    )
    db.commit()

    return RecurringDonationOut(
        id=recurring.id,
        campaign_id=recurring.campaign_id,
        donor_name=recurring.donor_name,
        donor_email=recurring.donor_email,
        amount_minor=recurring.amount_minor,
        currency=recurring.currency,
        frequency=recurring.frequency,
        status=recurring.status,
        next_billing_date=recurring.next_billing_date.isoformat(),
        total_payments=recurring.total_payments,
        total_amount_paid=recurring.total_amount_paid,
        created_at=recurring.created_at,
    )


@router.post("/recurring/{recurring_id}/resume")
def resume_recurring_donation(
    recurring_id: str,
    actor: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RecurringDonationOut:
    """Resume a paused recurring donation. Donor or platform admin only."""
    recurring = _manageable_recurring_or_404(db, recurring_id, actor)

    if recurring.status != "PAUSED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Recurring donation is not paused")

    recurring.status = "ACTIVE"
    recurring.paused_at = None
    campaign = db.get(Campaign, recurring.campaign_id)

    # Audit is staged in the same transaction as the resume, then committed together.
    record_audit(
        db,
        action="recurring_donation.resumed",
        resource_type="recurring_donation",
        resource_id=recurring.id,
        actor_user_id=actor.id,
        org_id=campaign.ngo_id if campaign else None,
        details={"subscription_id": recurring.gateway_subscription_id},
    )
    db.commit()

    return RecurringDonationOut(
        id=recurring.id,
        campaign_id=recurring.campaign_id,
        donor_name=recurring.donor_name,
        donor_email=recurring.donor_email,
        amount_minor=recurring.amount_minor,
        currency=recurring.currency,
        frequency=recurring.frequency,
        status=recurring.status,
        next_billing_date=recurring.next_billing_date.isoformat(),
        total_payments=recurring.total_payments,
        total_amount_paid=recurring.total_amount_paid,
        created_at=recurring.created_at,
    )


@router.post("/recurring/{recurring_id}/cancel")
def cancel_recurring_donation(
    recurring_id: str,
    actor: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RecurringDonationOut:
    """Cancel a recurring donation. Donor or platform admin only."""
    recurring = _manageable_recurring_or_404(db, recurring_id, actor)

    if recurring.status == "CANCELLED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Recurring donation is already cancelled")

    recurring.status = "CANCELLED"
    recurring.cancelled_at = datetime.now(UTC)
    campaign = db.get(Campaign, recurring.campaign_id)

    # Audit is staged in the same transaction as the cancellation, then committed together.
    record_audit(
        db,
        action="recurring_donation.cancelled",
        resource_type="recurring_donation",
        resource_id=recurring.id,
        actor_user_id=actor.id,
        org_id=campaign.ngo_id if campaign else None,
        details={"subscription_id": recurring.gateway_subscription_id},
    )
    db.commit()

    return RecurringDonationOut(
        id=recurring.id,
        campaign_id=recurring.campaign_id,
        donor_name=recurring.donor_name,
        donor_email=recurring.donor_email,
        amount_minor=recurring.amount_minor,
        currency=recurring.currency,
        frequency=recurring.frequency,
        status=recurring.status,
        next_billing_date=recurring.next_billing_date.isoformat(),
        total_payments=recurring.total_payments,
        total_amount_paid=recurring.total_amount_paid,
        created_at=recurring.created_at,
    )
