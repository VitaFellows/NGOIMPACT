"""Who may read a receipt or a payment, resend a certificate, or share a campaign.

A tax receipt carries the donor's PAN and email, and a payment the donor's name and email, so
each is shown only to the payment's signed-in donor or a platform admin. Anyone else gets the
same 404 as for an unknown id. Money and share links go only to campaigns the public may see.
"""

from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditEvent, EmailQueue, NgoProfile, Payment, ProfileStatus, RecurringDonation, TaxReceipt
from tests.helpers import auth, user_token
from tests.test_receipt_issuance import _admin, _approve_pan, _campaign, _ngo, _pay


def _paid_with_certificate(client) -> tuple[str, str, str, str]:
    """(donor token, campaign id, payment id, receipt id) for a payment that got its certificate."""
    donor = user_token(client, "donor@example.com")
    _approve_pan("donor@example.com")
    campaign_id = _campaign(_ngo(client))
    payment_id = _pay(client, campaign_id, donor)
    with SessionLocal() as db:
        receipt_id = db.scalar(select(TaxReceipt.id).where(TaxReceipt.payment_id == payment_id))
    assert receipt_id is not None
    return donor, campaign_id, payment_id, receipt_id


def _reads(payment_id: str, receipt_id: str) -> list[str]:
    return [f"/receipts/{receipt_id}", f"/receipts/by-payment/{payment_id}", f"/payments/donation/{payment_id}"]


# ------------------------------------------------------------------------- reads

def test_receipts_and_payments_need_a_session(client):
    _, _, payment_id, receipt_id = _paid_with_certificate(client)
    for path in _reads(payment_id, receipt_id):
        assert client.get(path).status_code == 401, path


def test_another_user_gets_404_with_no_pan_or_email(client):
    _, _, payment_id, receipt_id = _paid_with_certificate(client)
    stranger = user_token(client, "stranger@example.com")
    for path in _reads(payment_id, receipt_id):
        r = client.get(path, headers=auth(stranger))
        assert r.status_code == 404, path
        assert "donor@example.com" not in r.text and "ABCDE1234F" not in r.text


def test_the_donor_and_a_platform_admin_can_read(client):
    donor, _, payment_id, receipt_id = _paid_with_certificate(client)
    admin = _admin(client)
    for token in (donor, admin):
        for path in _reads(payment_id, receipt_id):
            assert client.get(path, headers=auth(token)).status_code == 200, path
    assert client.get(f"/receipts/{receipt_id}", headers=auth(donor)).json()["donor_pan"] == "ABCDE1234F"


def test_a_payment_made_without_an_account_is_visible_to_admins_only(client):
    same_email = user_token(client, "donor@example.com")  # the payment's email, but not linked to this account
    campaign_id = _campaign(_ngo(client))
    payment_id = _pay(client, campaign_id, token=None)
    assert client.get(f"/payments/donation/{payment_id}", headers=auth(same_email)).status_code == 404
    assert client.get(f"/payments/donation/{payment_id}", headers=auth(_admin(client))).status_code == 200


# --------------------------------------------------------------------- send-email

def _unsent(receipt_id: str) -> None:
    """As if the email at payment completion had failed, so there is something to send."""
    with SessionLocal() as db:
        db.get(TaxReceipt, receipt_id).email_sent_at = None
        db.commit()


def _certificate_emails() -> int:
    with SessionLocal() as db:
        return len(db.scalars(select(EmailQueue).where(EmailQueue.event_type == "tax_receipt_issued")).all())


def test_send_email_needs_the_donor_or_an_admin(client):
    _, _, _, receipt_id = _paid_with_certificate(client)
    _unsent(receipt_id)
    before = _certificate_emails()
    assert client.post(f"/receipts/{receipt_id}/send-email").status_code == 401
    stranger = user_token(client, "stranger@example.com")
    assert client.post(f"/receipts/{receipt_id}/send-email", headers=auth(stranger)).status_code == 404
    with SessionLocal() as db:
        assert db.get(TaxReceipt, receipt_id).email_sent_at is None
    assert _certificate_emails() == before


def test_send_email_sends_marks_and_audits_with_the_requester(client):
    donor, _, _, receipt_id = _paid_with_certificate(client)
    _unsent(receipt_id)
    before = _certificate_emails()

    r = client.post(f"/receipts/{receipt_id}/send-email", headers=auth(donor))
    assert r.status_code == 200, r.text
    assert _certificate_emails() == before + 1
    with SessionLocal() as db:
        assert db.get(TaxReceipt, receipt_id).email_sent_at is not None
        rows = db.scalars(
            select(AuditEvent).where(AuditEvent.action == "tax_receipt.email_sent", AuditEvent.resource_id == receipt_id)
        ).all()
        assert rows and rows[-1].actor_user_id is not None

    again = client.post(f"/receipts/{receipt_id}/send-email", headers=auth(donor))
    assert again.status_code == 409
    assert _certificate_emails() == before + 1


# ------------------------------------------------------------------------- share

def _shares(campaign_id: str) -> list[AuditEvent]:
    # The audit log is never cleared between tests, so filter by the campaign under test.
    with SessionLocal() as db:
        return list(db.scalars(
            select(AuditEvent).where(AuditEvent.action == "campaign.shared", AuditEvent.resource_id == campaign_id)
        ).all())


def test_share_works_for_a_public_campaign_and_keeps_no_typed_name(client):
    campaign_id = _campaign(_ngo(client))
    r = client.post(
        "/social/share", json={"campaign_id": campaign_id, "platform": "WHATSAPP", "donor_name": "Someone Else"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["share_url"].startswith("https://wa.me/")
    rows = _shares(campaign_id)
    assert len(rows) == 1 and "donor_name" not in (rows[0].details or {})


def test_share_refuses_a_campaign_the_public_cannot_see(client):
    org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    with SessionLocal() as db:
        db.scalar(select(NgoProfile).where(NgoProfile.org_id == org_id)).status = ProfileStatus.DRAFT
        db.commit()
    r = client.post("/social/share", json={"campaign_id": campaign_id, "platform": "WHATSAPP"})
    assert r.status_code == 404
    assert _shares(campaign_id) == []


# ------------------------------------------------------------- money needs a public NGO

def test_no_payment_or_pledge_for_a_live_campaign_of_an_unpublished_ngo(client):
    org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    with SessionLocal() as db:
        db.scalar(select(NgoProfile).where(NgoProfile.org_id == org_id)).status = ProfileStatus.DRAFT
        db.commit()
    donor = user_token(client, "donor@example.com")
    body = {"campaign_id": campaign_id, "donor_name": "Demo Donor", "donor_email": "donor@example.com",
            "amount_minor": 50_000}
    assert client.post("/payments/initiate", json=body, headers=auth(donor)).status_code == 404
    assert client.post(
        "/payments/recurring/create", json={**body, "frequency": "MONTHLY"}, headers=auth(donor)
    ).status_code == 404
    with SessionLocal() as db:
        assert db.scalars(select(Payment).where(Payment.campaign_id == campaign_id)).all() == []
        assert db.scalars(select(RecurringDonation).where(RecurringDonation.campaign_id == campaign_id)).all() == []


def test_certificate_numbers_are_sequential(client):
    donor = user_token(client, "donor@example.com")
    _approve_pan("donor@example.com")
    campaign_id = _campaign(_ngo(client))
    first, second = _pay(client, campaign_id, donor), _pay(client, campaign_id, donor)
    with SessionLocal() as db:
        numbers = [
            db.scalar(select(TaxReceipt.receipt_number).where(TaxReceipt.payment_id == p)) for p in (first, second)
        ]
    assert numbers[0] != numbers[1]
    assert int(numbers[1].rsplit("-", 1)[1]) == int(numbers[0].rsplit("-", 1)[1]) + 1
