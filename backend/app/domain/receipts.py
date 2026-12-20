"""80G tax certificates, and the confirmation emails for a completed payment.

Deterministic: whether a certificate may be issued is decided by certificate_refusal() alone,
never by AI or by what a donor claims. A certificate needs all of:
- a COMPLETED payment;
- an NGO that may issue 80G certificates: verified by the platform, holding a Section 80G
  document a reviewer approved (and that the NGO has not stated has lapsed), and with its 80G
  registration number on its profile, since the certificate must print it;
- a donor with a PAN verification a reviewer approved. The certificate prints that PAN, never
  one supplied with a request.

Both ways a certificate comes into being, automatically when a payment completes and on the
donor's request (POST /receipts/generate), go through issue_tax_receipt(), so the two cannot
diverge. A donor who gets no certificate still gets a donation confirmation that says why.
"""

import asyncio
import html
from datetime import UTC, date, datetime

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.domain.compliance import has_current_approved_document
from app.email_service import EMAIL_TEMPLATES, EmailMessage, EventType, get_email_provider
from app.models import (
    Campaign,
    DocumentType,
    EmailQueue,
    NgoProfile,
    Organization,
    OrgType,
    PanVerification,
    Payment,
    ReviewStatus,
    SentEmail,
    TaxReceipt,
    VerificationStatus,
)

# Postgres advisory-lock key that serializes certificate issuance. Receipt numbers are
# sequential per year, so two certificates issued at once must not both read the same count.
_RECEIPT_ISSUE_LOCK = 80_801

# Why a certificate was refused. Codes, so callers can word their own message.
NOT_COMPLETED = "NOT_COMPLETED"
NGO_NOT_ELIGIBLE = "NGO_NOT_ELIGIBLE"
PAN_NOT_VERIFIED = "PAN_NOT_VERIFIED"

_REFUSAL_MESSAGES = {
    NOT_COMPLETED: "Only completed payments can have a tax certificate",
    NGO_NOT_ELIGIBLE: "This organization cannot issue 80G tax certificates through Imparency",
    PAN_NOT_VERIFIED: (
        "An 80G tax certificate needs a verified PAN. Verify your PAN from your dashboard, "
        "then request the certificate again"
    ),
}


class CertificateRefused(ValueError):
    """No 80G certificate may be issued for this payment. The message is shown to the requester."""

    def __init__(self, reason: str):
        super().__init__(_REFUSAL_MESSAGES[reason])
        self.reason = reason


def _rupees(amount_minor: int) -> str:
    return f"₹{amount_minor / 100:,.2f}"


def _html(text: str) -> str:
    """Plain text as an HTML email body. Everything is escaped, so an org name, donor name or
    any other stored string can never add markup (links, images) to a platform email."""
    return f"<p>{html.escape(text)}</p>"


def _one_line(value: str) -> str:
    """Collapse whitespace, including CR/LF, for use in an email subject."""
    return " ".join(value.split())


def _send_now(db: Session, *, recipient_email: str, recipient_user_id: str | None, event_type: EventType,
              subject: str, html_body: str, text_body: str) -> bool:
    """Record the email as queued, attempt delivery immediately, and record the outcome.

    There is no background worker running in this environment, so queuing alone would
    never actually deliver anything; sending inline keeps the record (EmailQueue,
    SentEmail) consistent with what a worker-based delivery would have produced.
    """
    message = EmailMessage(
        recipient_email=recipient_email,
        recipient_user_id=recipient_user_id,
        event_type=event_type.value,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )
    queued = EmailQueue(
        recipient_email=recipient_email,
        recipient_user_id=recipient_user_id,
        event_type=event_type.value,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        template_name=EMAIL_TEMPLATES[event_type]["template"],
    )
    db.add(queued)
    db.flush()

    provider = get_email_provider()
    success, external_id = asyncio.run(provider.send(message))

    if success:
        queued.status = "SENT"
        queued.sent_at = datetime.now(UTC)
        db.add(SentEmail(
            email_queue_id=queued.id,
            recipient_email=recipient_email,
            recipient_user_id=recipient_user_id,
            event_type=event_type.value,
            subject=subject,
            delivery_provider=provider.__class__.__name__,
            external_message_id=external_id,
        ))
    else:
        queued.status = "FAILED"
        queued.error_message = external_id or "Unknown error"
    db.flush()
    return success


def _approved_pan(db: Session, user_id: str) -> PanVerification | None:
    """The user's most recent PAN submission that a reviewer approved, or None."""
    return db.scalar(
        select(PanVerification)
        .where(PanVerification.user_id == user_id, PanVerification.review_status == ReviewStatus.APPROVED)
        .order_by(PanVerification.uploaded_at.desc())
        .limit(1)
    )


def ngo_may_issue_80g(db: Session, ngo: Organization) -> bool:
    """True when 80G certificates may be issued in this organization's name."""
    if ngo.org_type is not OrgType.NGO or ngo.verification_status is not VerificationStatus.APPROVED:
        return False
    profile = db.scalar(select(NgoProfile).where(NgoProfile.org_id == ngo.id))
    if profile is None or not (profile.section_80g_number or "").strip():
        return False
    return has_current_approved_document(db, ngo.id, DocumentType.SECTION_80G)


def certificate_refusal(
    db: Session, payment: Payment, campaign: Campaign | None, ngo: Organization | None
) -> str | None:
    """None if an 80G certificate may be issued for this payment; otherwise the refusal code.

    The one gate for every certificate. The NGO is checked before the donor's PAN so that a
    donor is only told to verify their PAN when that is all that stands in the way.
    """
    if payment.status != "COMPLETED":
        return NOT_COMPLETED
    if campaign is None or ngo is None or not ngo_may_issue_80g(db, ngo):
        return NGO_NOT_ELIGIBLE
    if not payment.donor_user_id or _approved_pan(db, payment.donor_user_id) is None:
        return PAN_NOT_VERIFIED
    return None


def _generate_tax_receipt(
    db: Session, payment: Payment, campaign: Campaign, ngo: Organization, *, actor_user_id: str | None
) -> TaxReceipt:
    pan_submission = _approved_pan(db, payment.donor_user_id)
    profile = db.scalar(select(NgoProfile).where(NgoProfile.org_id == ngo.id))

    year = datetime.now(UTC).year
    count = (
        db.scalar(
            select(func.count()).select_from(TaxReceipt)
            .where(TaxReceipt.created_at >= datetime(year, 1, 1, tzinfo=UTC))
        )
        + 1
    )
    receipt = TaxReceipt(
        payment_id=payment.id,
        receipt_number=f"TR-{year}-{count:05d}",
        donor_name=payment.donor_name,
        donor_email=payment.donor_email,
        donor_pan=pan_submission.pan_number,
        amount_minor=payment.amount_minor,
        currency=payment.currency,
        ngo_name=ngo.name,
        ngo_80g_number=profile.section_80g_number,
        ngo_registration_number=profile.registration_number,
        receipt_date=date.today(),
    )
    db.add(receipt)
    db.flush()
    record_audit(
        db,
        action="tax_receipt.generated",
        resource_type="tax_receipt",
        resource_id=receipt.id,
        actor_user_id=actor_user_id,
        org_id=campaign.ngo_id,
        details={"payment_id": payment.id, "amount": payment.amount_minor, "receipt_number": receipt.receipt_number},
    )
    return receipt


def issue_tax_receipt(db: Session, payment: Payment, *, actor_user_id: str | None) -> TaxReceipt:
    """The payment's 80G certificate: the one already issued, or a new one if every gate passes.

    Stages the receipt and its audit row in the caller's transaction; the caller commits.
    Raises CertificateRefused when no certificate may be issued.

    Holds a transaction-scoped lock until the caller commits, so concurrent issuance can
    neither number two certificates alike nor issue two for one payment.
    """
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _RECEIPT_ISSUE_LOCK})
    existing = db.scalar(select(TaxReceipt).where(TaxReceipt.payment_id == payment.id))
    if existing is not None:
        return existing
    campaign = db.get(Campaign, payment.campaign_id)
    ngo = db.get(Organization, campaign.ngo_id) if campaign else None
    refusal = certificate_refusal(db, payment, campaign, ngo)
    if refusal is not None:
        raise CertificateRefused(refusal)
    return _generate_tax_receipt(db, payment, campaign, ngo, actor_user_id=actor_user_id)


def send_payment_confirmation_and_certificate(db: Session, payment: Payment) -> TaxReceipt | None:
    """Called once a payment reaches COMPLETED. Commits its own work.

    Always sends a donation confirmation. Additionally issues and emails an 80G tax
    certificate when issue_tax_receipt() allows it; otherwise the confirmation says why there
    is none, and nothing claiming to be a tax certificate is sent.
    """
    campaign = db.get(Campaign, payment.campaign_id)
    ngo = db.get(Organization, campaign.ngo_id) if campaign else None
    ngo_name = ngo.name if ngo else "the organization"

    refusal: str | None = None
    try:
        receipt: TaxReceipt | None = issue_tax_receipt(db, payment, actor_user_id=payment.donor_user_id)
    except CertificateRefused as exc:
        receipt, refusal = None, exc.reason

    amount = _rupees(payment.amount_minor)
    confirmation_subject = EMAIL_TEMPLATES[EventType.DONATION_CONFIRMATION]["subject"].format(ngo_name=_one_line(ngo_name))
    if receipt:
        confirmation_text = (
            f"Thank you for your donation of {amount} to {ngo_name}. "
            f"Your 80G tax certificate ({receipt.receipt_number}) is on its way in a separate email."
        )
    elif refusal == PAN_NOT_VERIFIED:
        confirmation_text = (
            f"Thank you for your donation of {amount} to {ngo_name}. "
            "To receive an 80G tax certificate for this donation, verify your PAN from your dashboard."
        )
    else:
        confirmation_text = (
            f"Thank you for your donation of {amount} to {ngo_name}. "
            "This organization cannot issue 80G tax certificates through Imparency, "
            "so no tax certificate comes with this donation."
        )
    _send_now(
        db,
        recipient_email=payment.donor_email,
        recipient_user_id=payment.donor_user_id,
        event_type=EventType.DONATION_CONFIRMATION,
        subject=confirmation_subject,
        html_body=_html(confirmation_text),
        text_body=confirmation_text,
    )
    record_audit(
        db,
        action="payment.confirmation_email_sent",
        resource_type="payment",
        resource_id=payment.id,
        actor_user_id=payment.donor_user_id,
        org_id=campaign.ngo_id if campaign else None,
        details={
            "recipient_email": payment.donor_email,
            "certificate_attached": receipt is not None,
            "certificate_refusal": refusal,
        },
    )

    if receipt is not None and receipt.email_sent_at is None:
        send_certificate_email(db, receipt, payment, actor_user_id=payment.donor_user_id)

    db.commit()
    return receipt


def send_certificate_email(db: Session, receipt: TaxReceipt, payment: Payment, *, actor_user_id: str | None) -> bool:
    """Email the donor their 80G certificate. True if the provider accepted it.

    On success, marks the receipt emailed and stages the audit row; on failure, the failed
    attempt stays recorded in the email queue and the receipt is left unmarked, so it can be
    sent again. The caller commits.
    """
    campaign = db.get(Campaign, payment.campaign_id)
    ngo_name = receipt.ngo_name
    subject = EMAIL_TEMPLATES[EventType.TAX_RECEIPT_ISSUED]["subject"].format(ngo_name=_one_line(ngo_name))
    body = (
        f"Your 80G tax certificate {receipt.receipt_number} for your donation of "
        f"{_rupees(receipt.amount_minor)} to {ngo_name} is attached."
    )
    sent = _send_now(
        db,
        recipient_email=receipt.donor_email,
        recipient_user_id=payment.donor_user_id,
        event_type=EventType.TAX_RECEIPT_ISSUED,
        subject=subject,
        html_body=_html(body),
        text_body=body,
    )
    if sent:
        receipt.email_sent_at = datetime.now(UTC)
        record_audit(
            db,
            action="tax_receipt.email_sent",
            resource_type="tax_receipt",
            resource_id=receipt.id,
            actor_user_id=actor_user_id,
            org_id=campaign.ngo_id if campaign else None,
            details={"recipient_email": receipt.donor_email},
        )
    return sent
