"""Donation amount limits, and what moves a campaign's public totals.

- Every donation and payment amount is capped at MAX_DONATION_MINOR, and the running totals
  are BIGINT, so no sequence of payments can overflow them.
- An unpaid (PENDING) campaign donation does not change amount_raised or donation_count.
"""

from sqlalchemy import func, select

from app.db import SessionLocal
from app.domain.money import MAX_DONATION_MINOR
from app.models import Campaign, CampaignDonation, DonationType, Payment, RecurringDonation
from tests.campaign_fixtures import campaign as _campaign
from tests.campaign_fixtures import ngo as _ngo
from tests.helpers import auth, user_token

INT4_MAX = 2_147_483_647


def _cash_type(campaign_id: str) -> str:
    with SessionLocal() as db:
        return db.scalar(select(DonationType.id).where(DonationType.campaign_id == campaign_id))


def _counters(campaign_id: str) -> tuple[int, int]:
    with SessionLocal() as db:
        c = db.get(Campaign, campaign_id)
        return c.amount_raised, c.donation_count


def _donation(campaign_id: str, **overrides) -> dict:
    return {"donation_type_id": _cash_type(campaign_id), "donor_name": "Asha Rao",
            "donor_email": "asha@example.com", "amount": 50_000, **overrides}


# ------------------------------------------------------------ amount ceiling (F9, F13, F20)

def test_campaign_donation_above_the_ceiling_is_refused_on_both_routes(client):
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    for route in ("donate", "donate-anonymous"):
        r = client.post(f"/campaigns/{campaign_id}/{route}", json=_donation(campaign_id, amount=MAX_DONATION_MINOR + 1))
        assert r.status_code == 422, route
        r = client.post(f"/campaigns/{campaign_id}/{route}", json=_donation(campaign_id, amount=INT4_MAX))
        assert r.status_code == 422, route
    with SessionLocal() as db:
        assert db.scalar(select(func.count(CampaignDonation.id))) == 0
    r = client.post(f"/campaigns/{campaign_id}/donate", json=_donation(campaign_id, amount=MAX_DONATION_MINOR))
    assert r.status_code == 201, r.text


def test_payment_above_the_ceiling_is_refused(client):
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    body = {"campaign_id": campaign_id, "donor_name": "Asha", "donor_email": "asha@example.com"}
    assert client.post("/payments/initiate", json={**body, "amount_minor": MAX_DONATION_MINOR + 1}).status_code == 422
    assert client.post("/payments/initiate", json={**body, "amount_minor": INT4_MAX}).status_code == 422
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Payment.id))) == 0
    assert client.post("/payments/initiate", json={**body, "amount_minor": MAX_DONATION_MINOR}).status_code == 201


def test_recurring_donation_above_the_ceiling_is_refused(client):
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    body = {"campaign_id": campaign_id, "donor_name": "Asha", "donor_email": "asha@example.com", "frequency": "MONTHLY"}
    r = client.post("/payments/recurring/create", json={**body, "amount_minor": MAX_DONATION_MINOR + 1})
    assert r.status_code == 422
    with SessionLocal() as db:
        assert db.scalar(select(func.count(RecurringDonation.id))) == 0
    r = client.post("/payments/recurring/create", json={**body, "amount_minor": MAX_DONATION_MINOR})
    assert r.status_code == 201, r.text


def test_amount_raised_keeps_counting_past_the_int4_range(client):
    """As int4, a total at 2,147,483,647 made every later payment for the campaign fail."""
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id, amount_raised=INT4_MAX)

    r = client.post("/payments/initiate", json={"campaign_id": campaign_id, "donor_name": "Asha",
                                                 "donor_email": "asha@example.com", "amount_minor": 50_000})
    assert r.status_code == 201, r.text
    r = client.post("/payments/verify", json={"payment_id": r.json()["payment_id"], "order_id": r.json()["order_id"],
                                              "signature": "mock-signature"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "COMPLETED"
    assert _counters(campaign_id) == (INT4_MAX + 50_000, 1)
    assert client.get(f"/campaigns/{campaign_id}").json()["amount_raised"] == INT4_MAX + 50_000


def test_recurring_total_amount_paid_is_bigint(client):
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    r = client.post("/payments/recurring/create", json={"campaign_id": campaign_id, "donor_name": "Asha",
                                                         "donor_email": "asha@example.com", "amount_minor": 50_000,
                                                         "frequency": "MONTHLY"})
    with SessionLocal() as db:
        recurring = db.get(RecurringDonation, r.json()["id"])
        recurring.total_amount_paid = INT4_MAX + 1
        db.commit()
    with SessionLocal() as db:
        assert db.get(RecurringDonation, r.json()["id"]).total_amount_paid == INT4_MAX + 1


# ------------------------------------------------------------ unpaid donations (F82)

def test_pending_campaign_donations_do_not_move_public_totals(client):
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    donor = user_token(client, "donor@example.com")

    assert client.post(f"/campaigns/{campaign_id}/donate-anonymous", json=_donation(campaign_id)).status_code == 201
    assert client.post(f"/campaigns/{campaign_id}/donate", json=_donation(campaign_id)).status_code == 201
    assert client.post(f"/campaigns/{campaign_id}/donate", json=_donation(campaign_id), headers=auth(donor)).status_code == 201

    assert _counters(campaign_id) == (0, 0)
    impact = client.get(f"/campaigns/{campaign_id}/impact").json()
    assert impact["amount_raised"] == 0 and impact["donation_count"] == 0 and impact["completion_percentage"] == 0
    with SessionLocal() as db:
        statuses = db.scalars(select(CampaignDonation.status).where(CampaignDonation.campaign_id == campaign_id)).all()
        assert statuses == ["PENDING"] * 3


def test_campaign_donation_in_another_currency_is_refused(client):
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    r = client.post(f"/campaigns/{campaign_id}/donate-anonymous", json=_donation(campaign_id, currency="USD"))
    assert r.status_code == 422
    with SessionLocal() as db:
        assert db.scalar(select(func.count(CampaignDonation.id))) == 0


def test_anonymous_donation_records_are_rate_limited_per_address(client):
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    body = _donation(campaign_id)
    codes = [client.post(f"/campaigns/{campaign_id}/donate-anonymous", json=body).status_code for _ in range(21)]
    assert codes[:20] == [201] * 20
    assert codes[20] == 429
