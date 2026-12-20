"""80G certificates: who may ask for one, which PAN it prints, and which NGOs may issue one.

POST /receipts/generate and the certificate issued when a payment completes share one gate
(app.domain.receipts.issue_tax_receipt). A certificate needs a COMPLETED payment, a verified
NGO holding a current, reviewer-approved Section 80G document and an 80G number, and a donor
whose PAN a reviewer approved. The PAN printed is always that approved PAN.
"""

from datetime import date, timedelta

from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import (
    AuditEvent,
    Campaign,
    Document,
    DocumentReviewDecision,
    DocumentType,
    EmailQueue,
    NgoProfile,
    Organization,
    PanVerification,
    ProfileStatus,
    ReviewStatus,
    TaxReceipt,
    User,
    VerificationStatus,
)
from tests.helpers import auth, login, make_platform_admin, user_token

APPROVED_PAN = "ABCDE1234F"


# ----------------------------------------------------------------------------- helpers

def _user_id(email: str) -> str:
    with SessionLocal() as db:
        return db.scalar(select(User.id).where(User.email == email))


def _ngo(client, *, verified=True, doc_decision=ReviewStatus.APPROVED, doc_valid_until=None,
         section_80g_number="80G-456", name="Shanti Trust") -> str:
    """An NGO org with a profile, set up directly so each 80G condition can be varied alone."""
    owner_email = "owner@ngo.org"
    token = user_token(client, owner_email)
    org_id = client.post("/orgs", json={"name": "Placeholder Trust", "org_type": "NGO"}, headers=auth(token)).json()["id"]
    owner_id = _user_id(owner_email)
    with SessionLocal() as db:
        org = db.get(Organization, org_id)
        # Set directly: the name is the payload under test in the escaping case.
        org.name = name
        org.verification_status = VerificationStatus.APPROVED if verified else VerificationStatus.PENDING
        profile = db.scalar(select(NgoProfile).where(NgoProfile.org_id == org_id))
        if profile is None:
            profile = NgoProfile(org_id=org_id)
            db.add(profile)
        profile.mission = "Clean water for all."
        profile.registration_number = "REG-123"
        profile.section_80g_number = section_80g_number
        profile.status = ProfileStatus.PUBLISHED
        if doc_decision is not None:
            doc = Document(
                org_id=org_id, doc_type=DocumentType.SECTION_80G, title="80G approval",
                original_filename="80g.pdf", content_type="application/pdf", size_bytes=1024,
                sha256=f"sha-80g-{org_id}", storage_key=f"80g-{org_id}", uploaded_by_user_id=owner_id,
                valid_until_stated=doc_valid_until, review_status=doc_decision,
            )
            db.add(doc)
            db.flush()
            if doc_decision is not ReviewStatus.PENDING_REVIEW:
                db.add(DocumentReviewDecision(
                    document_id=doc.id, reviewer_user_id=owner_id, decision=doc_decision,
                    reason="Reviewed", previous_status=ReviewStatus.PENDING_REVIEW,
                ))
        db.commit()
    return org_id


def _campaign(org_id: str) -> str:
    with SessionLocal() as db:
        campaign = Campaign(
            ngo_id=org_id, title="Clean Water", description="Wells.", mission="Safe water.",
            beneficiary_description="300 households", impact_statement="Fewer illnesses.",
            budget_total=500_000, duration_months=6, status="LIVE",
        )
        db.add(campaign)
        db.commit()
        return campaign.id


def _approve_pan(email: str, pan: str = APPROVED_PAN) -> None:
    with SessionLocal() as db:
        db.add(PanVerification(
            user_id=_user_id(email), pan_number=pan, original_filename="pan.pdf",
            content_type="application/pdf", size_bytes=10, sha256="0" * 64,
            storage_key=f"pan-{email}", review_status=ReviewStatus.APPROVED,
        ))
        db.commit()


def _pay(client, campaign_id: str, token: str | None = None, amount_minor: int = 50_000, verify: bool = True) -> str:
    headers = auth(token) if token else {}
    r = client.post(
        "/payments/initiate",
        json={"campaign_id": campaign_id, "donor_name": "Demo Donor", "donor_email": "donor@example.com",
              "amount_minor": amount_minor},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    payment_id, order_id = r.json()["payment_id"], r.json()["order_id"]
    if verify:
        r = client.post(
            "/payments/verify",
            json={"payment_id": payment_id, "order_id": order_id, "signature": "mock-signature"},
            headers=headers,
        )
        assert r.status_code == 200, r.text
    return payment_id


def _admin(client) -> str:
    user_token(client, "ops@platform.org")
    make_platform_admin("ops@platform.org")
    return login(client, "ops@platform.org")


def _receipt_count(payment_id: str) -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.count(TaxReceipt.id)).where(TaxReceipt.payment_id == payment_id))


def _generated_audits(payment_id: str) -> list[AuditEvent]:
    with SessionLocal() as db:
        return [
            e for e in db.scalars(select(AuditEvent).where(AuditEvent.action == "tax_receipt.generated")).all()
            if (e.details or {}).get("payment_id") == payment_id
        ]


def _donor_paid_before_pan_verification(client) -> tuple[str, str]:
    """A donor who paid an eligible NGO before verifying their PAN, so no certificate exists yet."""
    donor = user_token(client, "donor@example.com")
    campaign_id = _campaign(_ngo(client))
    payment_id = _pay(client, campaign_id, donor)
    assert _receipt_count(payment_id) == 0
    return donor, payment_id


# ------------------------------------------------------------ POST /receipts/generate: who

def test_generate_requires_login(client):
    _, payment_id = _donor_paid_before_pan_verification(client)
    _approve_pan("donor@example.com")

    r = client.post("/receipts/generate", json={"payment_id": payment_id})
    assert r.status_code == 401
    assert _receipt_count(payment_id) == 0


def test_generate_by_someone_other_than_the_donor_is_404_and_writes_nothing(client):
    _, payment_id = _donor_paid_before_pan_verification(client)
    _approve_pan("donor@example.com")
    stranger = user_token(client, "stranger@example.com")
    _approve_pan("stranger@example.com", pan="ZZZZZ9999Z")

    r = client.post("/receipts/generate", json={"payment_id": payment_id}, headers=auth(stranger))
    assert r.status_code == 404
    # Same answer as for a payment that does not exist, so ids reveal nothing.
    unknown = client.post("/receipts/generate", json={"payment_id": "00000000-0000-0000-0000-000000000000"},
                          headers=auth(stranger))
    assert unknown.status_code == 404 and unknown.json() == r.json()
    assert _receipt_count(payment_id) == 0
    assert _generated_audits(payment_id) == []


def test_generate_refuses_a_pan_in_the_request(client):
    donor, payment_id = _donor_paid_before_pan_verification(client)
    _approve_pan("donor@example.com")

    r = client.post("/receipts/generate", json={"payment_id": payment_id, "donor_pan": "QQQQQ1111Q"},
                    headers=auth(donor))
    assert r.status_code == 422
    assert _receipt_count(payment_id) == 0


# ------------------------------------------------------------ POST /receipts/generate: PAN

def test_generate_without_an_approved_pan_is_refused_and_writes_nothing(client):
    donor, payment_id = _donor_paid_before_pan_verification(client)
    # A pending submission is not a verified PAN.
    with SessionLocal() as db:
        db.add(PanVerification(
            user_id=_user_id("donor@example.com"), pan_number="PENDG1234P", original_filename="pan.pdf",
            content_type="application/pdf", size_bytes=10, sha256="1" * 64, storage_key="pan-pending",
        ))
        db.commit()

    r = client.post("/receipts/generate", json={"payment_id": payment_id}, headers=auth(donor))
    assert r.status_code == 422
    assert "verified PAN" in r.json()["detail"]
    assert _receipt_count(payment_id) == 0
    assert _generated_audits(payment_id) == []


def test_donor_who_verifies_pan_after_paying_gets_a_certificate_with_the_approved_pan(client):
    donor, payment_id = _donor_paid_before_pan_verification(client)
    _approve_pan("donor@example.com")

    r = client.post("/receipts/generate", json={"payment_id": payment_id}, headers=auth(donor))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["donor_pan"] == APPROVED_PAN
    assert body["ngo_80g_number"] == "80G-456"
    assert body["ngo_registration_number"] == "REG-123"

    audits = _generated_audits(payment_id)
    assert len(audits) == 1 and audits[0].actor_user_id == _user_id("donor@example.com")

    # Asking again returns the same certificate, and issues no second one.
    again = client.post("/receipts/generate", json={"payment_id": payment_id}, headers=auth(donor))
    assert again.status_code == 200
    assert again.json()["id"] == body["id"]
    assert _receipt_count(payment_id) == 1
    assert len(_generated_audits(payment_id)) == 1


def test_platform_admin_may_generate_and_the_certificate_carries_the_donors_pan(client):
    _, payment_id = _donor_paid_before_pan_verification(client)
    _approve_pan("donor@example.com")
    admin = _admin(client)
    _approve_pan("ops@platform.org", pan="ADMIN0000A")

    r = client.post("/receipts/generate", json={"payment_id": payment_id}, headers=auth(admin))
    assert r.status_code == 201, r.text
    assert r.json()["donor_pan"] == APPROVED_PAN
    assert _generated_audits(payment_id)[0].actor_user_id == _user_id("ops@platform.org")


def test_payment_made_without_an_account_never_gets_a_certificate(client):
    campaign_id = _campaign(_ngo(client))
    payment_id = _pay(client, campaign_id, token=None)
    admin = _admin(client)
    _approve_pan("ops@platform.org")

    r = client.post("/receipts/generate", json={"payment_id": payment_id}, headers=auth(admin))
    assert r.status_code == 422
    assert _receipt_count(payment_id) == 0


def test_generate_for_an_unpaid_payment_is_409(client):
    donor = user_token(client, "donor@example.com")
    _approve_pan("donor@example.com")
    payment_id = _pay(client, _campaign(_ngo(client)), donor, verify=False)

    r = client.post("/receipts/generate", json={"payment_id": payment_id}, headers=auth(donor))
    assert r.status_code == 409
    assert _receipt_count(payment_id) == 0


# ------------------------------------------------------------------ which NGOs may issue (F84)

def _paid_by_verified_donor(client, org_id: str) -> tuple[str, str]:
    donor = user_token(client, "donor@example.com")
    _approve_pan("donor@example.com")
    return donor, _pay(client, _campaign(org_id), donor)


def _assert_no_certificate_anywhere(client, donor: str, payment_id: str) -> None:
    assert _receipt_count(payment_id) == 0
    with SessionLocal() as db:
        confirmation = db.scalar(select(EmailQueue).where(EmailQueue.event_type == "donation_confirmation"))
        assert "cannot issue 80G tax certificates" in confirmation.text_body
        assert "verify your PAN" not in confirmation.text_body
        assert db.scalars(select(EmailQueue).where(EmailQueue.event_type == "tax_receipt_issued")).all() == []
    r = client.post("/receipts/generate", json={"payment_id": payment_id}, headers=auth(donor))
    assert r.status_code == 422
    assert _receipt_count(payment_id) == 0


def test_eligible_ngo_and_verified_donor_get_a_certificate_on_payment(client):
    _, payment_id = _paid_by_verified_donor(client, _ngo(client))
    with SessionLocal() as db:
        receipt = db.scalar(select(TaxReceipt).where(TaxReceipt.payment_id == payment_id))
        assert receipt is not None and receipt.donor_pan == APPROVED_PAN


def test_no_certificate_for_an_ngo_the_platform_has_not_verified(client):
    # An unverified NGO's campaign takes no payments at all, so the case that reaches the
    # certificate gate is an NGO whose verification was withdrawn while a payment was open.
    org_id = _ngo(client)
    donor = user_token(client, "donor@example.com")
    _approve_pan("donor@example.com")
    r = client.post(
        "/payments/initiate",
        json={"campaign_id": _campaign(org_id), "donor_name": "Demo Donor", "donor_email": "donor@example.com",
              "amount_minor": 50_000},
        headers=auth(donor),
    )
    assert r.status_code == 201, r.text
    payment_id, order_id = r.json()["payment_id"], r.json()["order_id"]
    with SessionLocal() as db:
        db.get(Organization, org_id).verification_status = VerificationStatus.PENDING
        db.commit()
    r = client.post(
        "/payments/verify",
        json={"payment_id": payment_id, "order_id": order_id, "signature": "mock-signature"},
        headers=auth(donor),
    )
    assert r.status_code == 200, r.text
    _assert_no_certificate_anywhere(client, donor, payment_id)


def test_no_certificate_for_an_ngo_without_a_section_80g_document(client):
    donor, payment_id = _paid_by_verified_donor(client, _ngo(client, doc_decision=None))
    _assert_no_certificate_anywhere(client, donor, payment_id)


def test_no_certificate_while_the_80g_document_awaits_review(client):
    donor, payment_id = _paid_by_verified_donor(client, _ngo(client, doc_decision=ReviewStatus.PENDING_REVIEW))
    _assert_no_certificate_anywhere(client, donor, payment_id)


def test_no_certificate_when_the_80g_document_was_rejected(client):
    donor, payment_id = _paid_by_verified_donor(client, _ngo(client, doc_decision=ReviewStatus.REJECTED))
    _assert_no_certificate_anywhere(client, donor, payment_id)


def test_no_certificate_when_the_ngo_stated_its_80g_approval_has_lapsed(client):
    lapsed = date.today() - timedelta(days=1)
    donor, payment_id = _paid_by_verified_donor(client, _ngo(client, doc_valid_until=lapsed))
    _assert_no_certificate_anywhere(client, donor, payment_id)


def test_no_certificate_without_an_80g_number_to_print(client):
    donor, payment_id = _paid_by_verified_donor(client, _ngo(client, section_80g_number="  "))
    _assert_no_certificate_anywhere(client, donor, payment_id)


def test_80g_document_valid_until_a_future_date_still_counts(client):
    _, payment_id = _paid_by_verified_donor(client, _ngo(client, doc_valid_until=date.today() + timedelta(days=30)))
    assert _receipt_count(payment_id) == 1


# ------------------------------------------------------------------ email HTML escaping (F33)

def test_org_name_markup_is_escaped_in_email_html(client):
    hostile = 'Seva Trust<p><a href="https://evil.example/80g">Download your 80G certificate</a></p>'
    _, payment_id = _paid_by_verified_donor(client, _ngo(client, name=hostile))
    assert _receipt_count(payment_id) == 1

    with SessionLocal() as db:
        emails = db.scalars(select(EmailQueue).where(EmailQueue.event_type.in_(
            ["donation_confirmation", "tax_receipt_issued"]))).all()
        assert len(emails) == 2
        for email in emails:
            assert "<a href" not in email.html_body
            assert "evil.example" in email.html_body  # still there, but as inert text
            assert "&lt;a href=&quot;https://evil.example/80g&quot;&gt;" in email.html_body
            # The plain-text part is plain text, and the subject is a single line.
            assert hostile in email.text_body
            assert "\n" not in email.subject

