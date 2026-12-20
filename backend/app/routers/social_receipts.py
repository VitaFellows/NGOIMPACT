"""Social sharing and tax receipt generation."""

import base64
import json
from datetime import UTC, datetime
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.db import get_db
from app.deps import get_current_user
from app.domain.receipts import CertificateRefused, issue_tax_receipt
from app.models import Campaign, Payment, TaxReceipt, User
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
    db: Session = Depends(get_db),
) -> SocialShareOut:
    """Generate social share link for a campaign."""
    # Verify campaign exists
    campaign = db.get(Campaign, payload.campaign_id)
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

    # Record share event in audit
    record_audit(
        db,
        action="campaign.shared",
        resource_type="campaign",
        resource_id=campaign.id,
        org_id=campaign.ngo_id,
        details={"platform": platform, "donor_name": payload.donor_name},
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
    db: Session = Depends(get_db),
) -> dict:
    """Send tax receipt via email."""
    receipt = db.get(TaxReceipt, receipt_id)
    if receipt is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tax receipt not found")

    if receipt.email_sent_at:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already sent")

    # In production, would send email with PDF attachment
    # For now, just mark as sent
    receipt.email_sent_at = datetime.now(UTC)
    db.commit()

    record_audit(
        db,
        action="tax_receipt.email_sent",
        resource_type="tax_receipt",
        resource_id=receipt.id,
        details={"recipient_email": receipt.donor_email},
    )
    db.commit()

    return {"status": "email_sent", "recipient": receipt.donor_email}


@router_receipts.get("/{receipt_id}", response_model=TaxReceiptOut)
def get_tax_receipt(
    receipt_id: str,
    db: Session = Depends(get_db),
) -> TaxReceiptOut:
    """Get tax receipt details."""
    receipt = db.get(TaxReceipt, receipt_id)
    if receipt is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tax receipt not found")

    return _receipt_out(receipt)


@router_receipts.get("/by-payment/{payment_id}", response_model=TaxReceiptOut)
def get_receipt_by_payment(
    payment_id: str,
    db: Session = Depends(get_db),
) -> TaxReceiptOut:
    """Get tax receipt by payment ID."""
    receipt = db.query(TaxReceipt).filter(TaxReceipt.payment_id == payment_id).first()
    if receipt is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tax receipt not found")

    return _receipt_out(receipt)
