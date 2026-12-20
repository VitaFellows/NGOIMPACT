"""Social sharing and tax receipt generation."""

from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.db import get_db
from app.deps import get_current_user, get_current_user_optional
from app.domain.receipts import CertificateRefused, issue_tax_receipt, send_certificate_email
from app.domain.visibility import public_campaign
from app.models import Payment, TaxReceipt, User
from app.schemas import SocialShareIn, SocialShareOut, TaxReceiptGenerateIn, TaxReceiptOut

router = APIRouter(prefix="/social", tags=["social-sharing"])


def _generate_share_text(campaign_title: str, donor_name: Optional[str] = None, amount: Optional[int] = None) -> str:
    """Generate shareable text for social platforms."""
    base_text = f"I just donated to '{campaign_title}' on Vitainspire! 🎉"

    if donor_name and amount:
        base_text = f"I, {donor_name}, just donated ₹{amount / 100000:.1f}L to '{campaign_title}' on Vitainspire! 💙"

    return base_text


@router.post("/share", response_model=SocialShareOut)
def generate_social_share(
    payload: SocialShareIn,
    user: User | None = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
) -> SocialShareOut:
    """Share links for a campaign the public may see; anything else is 404 like an unknown id."""
    campaign = public_campaign(db, payload.campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")

    # Generate share text
    share_text = _generate_share_text(
        campaign.title,
        payload.donor_name,
        payload.donation_amount
    )

    # Campaign URL
    campaign_url = f"https://vitainspire.org/campaigns/{payload.campaign_id}"

    platform = payload.platform.upper()

    if platform == "WHATSAPP":
        # WhatsApp share URL
        share_url = f"https://wa.me/?text={quote(share_text)}%20{quote(campaign_url)}"
        preview_text = f"{share_text} {campaign_url}"

    elif platform == "TWITTER":
        # Twitter share URL
        share_url = f"https://twitter.com/intent/tweet?text={quote(share_text)}&url={quote(campaign_url)}&hashtags=fundraising,ngo,impact"
        preview_text = f"{share_text} {campaign_url}"

    elif platform == "LINKEDIN":
        # LinkedIn share URL
        share_url = f"https://www.linkedin.com/sharing/share-offsite/?url={quote(campaign_url)}"
        preview_text = f"{share_text} {campaign_url}"

    elif platform == "EMAIL":
        # Email share URL
        subject = f"Check out this fundraising campaign: {campaign.title}"
        body = f"{share_text}\n\n{campaign_url}"
        share_url = f"mailto:?subject={quote(subject)}&body={quote(body)}"
        preview_text = f"Subject: {subject}\n\n{body}"

    elif platform == "FACEBOOK":
        # Facebook share URL
        share_url = f"https://www.facebook.com/sharer/sharer.php?u={quote(campaign_url)}"
        preview_text = f"{share_text} {campaign_url}"

    else:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unsupported platform")

    # The caller-typed donor name is not stored: it is unverified and may be anyone's name.
    record_audit(
        db,
        action="campaign.shared",
        resource_type="campaign",
        resource_id=campaign.id,
        actor_user_id=user.id if user else None,
        org_id=campaign.ngo_id,
        details={"platform": platform},
    )
    db.commit()

    return SocialShareOut(
        platform=platform,
        share_url=share_url,
        preview_text=preview_text,
    )


# ============================================================================
# Tax Receipt Generation
# ============================================================================

router_receipts = APIRouter(prefix="/receipts", tags=["tax-receipts"])


def _receipt_for_viewer_or_404(db: Session, receipt: TaxReceipt | None, viewer: User) -> TaxReceipt:
    """The receipt, if the viewer is the paying donor or a platform admin; otherwise 404.

    A receipt carries the donor's PAN and email, so it is never shown to anyone else, and
    a receipt the viewer may not see is indistinguishable from one that does not exist.
    """
    if receipt is not None and not viewer.is_platform_admin:
        payment = db.get(Payment, receipt.payment_id)
        if payment is None or payment.donor_user_id is None or payment.donor_user_id != viewer.id:
            receipt = None
    if receipt is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tax receipt not found")
    return receipt


def _receipt_out(receipt: TaxReceipt) -> TaxReceiptOut:
    return TaxReceiptOut(
        id=receipt.id,
        receipt_number=receipt.receipt_number,
        donor_name=receipt.donor_name,
        donor_email=receipt.donor_email,
        amount_minor=receipt.amount_minor,
        currency=receipt.currency,
        ngo_name=receipt.ngo_name,
        donor_pan=receipt.donor_pan,
        ngo_80g_number=receipt.ngo_80g_number,
        ngo_registration_number=receipt.ngo_registration_number,
        receipt_date=receipt.receipt_date.isoformat(),
        pdf_url=receipt.pdf_url,
        email_sent_at=receipt.email_sent_at.isoformat() if receipt.email_sent_at else None,
        created_at=receipt.created_at.isoformat(),
    )


@router_receipts.post("/generate", response_model=TaxReceiptOut, status_code=status.HTTP_201_CREATED)
def generate_tax_receipt(
    payload: TaxReceiptGenerateIn,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TaxReceiptOut:
    """Issue the 80G certificate for a completed payment, e.g. after the donor verified their PAN.

    Only the payment's donor, or a platform admin, may ask; anyone else gets the same 404 as
    for an unknown payment. The request carries no PAN: the certificate prints the donor's
    approved PAN verification. Issuance goes through app.domain.receipts.issue_tax_receipt,
    the same gates and code as the certificate issued when a payment completes, so a refusal
    there (NGO not eligible, PAN not verified) is a 422 here and nothing is written.
    Returns 200 with the certificate already issued, if there is one.
    """
    payment = db.get(Payment, payload.payment_id)
    is_donor = payment is not None and payment.donor_user_id is not None and payment.donor_user_id == user.id
    if payment is None or not (is_donor or user.is_platform_admin):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")

    if payment.status != "COMPLETED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only completed payments can have tax receipts")

    existing = db.scalar(select(TaxReceipt).where(TaxReceipt.payment_id == payment.id))
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return _receipt_out(existing)

    try:
        receipt = issue_tax_receipt(db, payment, actor_user_id=user.id)
    except CertificateRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))
    # The receipt and its audit row are committed together.
    db.commit()
    return _receipt_out(receipt)


@router_receipts.post("/{receipt_id}/send-email")
def send_tax_receipt_email(
    receipt_id: str,
    viewer: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Email the certificate to the donor's address on the receipt, if it has not been sent.

    Donor or platform admin only. The email goes through the configured provider; the
    receipt is marked sent only if the provider accepted it.
    """
    receipt = _receipt_for_viewer_or_404(
        db, db.get(TaxReceipt, receipt_id, with_for_update=True), viewer
    )
    if receipt.email_sent_at:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already sent")

    payment = db.get(Payment, receipt.payment_id)
    sent = send_certificate_email(db, receipt, payment, actor_user_id=viewer.id)
    # Commit either way: on failure, the failed attempt stays recorded in the email queue.
    db.commit()
    if not sent:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The email could not be sent. Try again later.")
    return {"status": "email_sent", "recipient": receipt.donor_email}


@router_receipts.get("/{receipt_id}", response_model=TaxReceiptOut)
def get_tax_receipt(
    receipt_id: str,
    viewer: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TaxReceiptOut:
    """A tax receipt, for its donor or a platform admin."""
    return _receipt_out(_receipt_for_viewer_or_404(db, db.get(TaxReceipt, receipt_id), viewer))


@router_receipts.get("/by-payment/{payment_id}", response_model=TaxReceiptOut)
def get_receipt_by_payment(
    payment_id: str,
    viewer: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TaxReceiptOut:
    """A payment's tax receipt, for its donor or a platform admin."""
    receipt = db.scalar(select(TaxReceipt).where(TaxReceipt.payment_id == payment_id))
    return _receipt_out(_receipt_for_viewer_or_404(db, receipt, viewer))
