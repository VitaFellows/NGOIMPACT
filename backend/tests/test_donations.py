from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditEvent, Organization, VerificationStatus
from tests.helpers import auth, login, make_platform_admin, user_token

BILLING = {
    "line1": "221B Baker Street",
    "city": "Bengaluru",
    "state": "Karnataka",
    "postal_code": "560001",
    "country": "India",
}

GOOD_DONATION = {
    "donor_name": "Asha Rao",
    "donor_email": "asha@example.com",
    "billing_address": BILLING,
    "amount": "500.00",
}


def _create_org(client, token, org_type="NGO", name="Shanti Trust"):
    r = client.post("/orgs", json={"name": name, "org_type": org_type}, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _approve(client, org_id):
    user_token(client, "ops@platform.org")
    make_platform_admin("ops@platform.org")
    admin = login(client, "ops@platform.org")
    r = client.post(f"/admin/organizations/{org_id}/verification", json={"decision": "APPROVED"}, headers=auth(admin))
    assert r.status_code == 200, r.text


def _verified_published_ngo(client):
    token = user_token(client, "owner@ngo.org")
    org = _create_org(client, token)
    client.put(
        f"/orgs/{org}/profile",
        json={"mission": "Water for all", "sectors": ["Water"], "geographies": ["Odisha"]},
        headers=auth(token),
    )
    _approve(client, org)
    client.post(f"/orgs/{org}/profile/publish", headers=auth(token))
    return token, org


def test_anonymous_donation_succeeds_and_is_recorded(client):
    token, org = _verified_published_ngo(client)
    r = client.post(f"/public/ngos/{org}/donations", json=GOOD_DONATION)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["amount_minor"] == 50000
    assert body["currency"] == "INR"
    assert body["billing_address"]["city"] == "Bengaluru"

    with SessionLocal() as db:
        ev = db.scalar(select(AuditEvent).where(AuditEvent.action == "donation.received", AuditEvent.org_id == org))
        assert ev is not None and ev.actor_user_id is None

    org_view = client.get(f"/orgs/{org}/donations", headers=auth(token))
    assert org_view.status_code == 200 and len(org_view.json()) == 1


UNAVAILABLE = {"detail": "This NGO is not available for donations"}


def test_donation_to_unverified_ngo_is_rejected(client):
    token = user_token(client, "owner@ngo.org")
    org = _create_org(client, token)
    r = client.post(f"/public/ngos/{org}/donations", json=GOOD_DONATION)
    assert r.status_code == 404
    assert r.json() == UNAVAILABLE


def test_donation_to_csr_organization_is_rejected(client):
    token = user_token(client, "csr@foundation.org")
    org = _create_org(client, token, org_type="CSR", name="Acme Foundation")
    r = client.post(f"/public/ngos/{org}/donations", json=GOOD_DONATION)
    assert r.status_code == 404
    assert r.json() == UNAVAILABLE


def test_every_reason_an_org_cannot_take_donations_gives_the_same_answer(client):
    """No status or wording difference reveals whether an org exists, is an NGO, is verified or is published."""
    owner = user_token(client, "owner@ngo.org")
    unverified = _create_org(client, owner)
    csr_owner = user_token(client, "csr@foundation.org")
    csr = _create_org(client, csr_owner, org_type="CSR", name="Acme Foundation")
    unpublished_owner = user_token(client, "owner@unpublished.org")
    unpublished = _create_org(client, unpublished_owner, name="Quiet Trust")
    _approve(client, unpublished)
    rejected_owner = user_token(client, "owner@rejected.org")
    rejected = _create_org(client, rejected_owner, name="Rejected Trust")
    with SessionLocal() as db:
        db.get(Organization, rejected).verification_status = VerificationStatus.REJECTED
        db.commit()

    answers = []
    for org in ("00000000-0000-0000-0000-000000000000", csr, unverified, unpublished, rejected):
        r = client.post(f"/public/ngos/{org}/donations", json=GOOD_DONATION)
        answers.append((r.status_code, r.json()))
    assert answers == [(404, UNAVAILABLE)] * 5

    with SessionLocal() as db:
        received = select(AuditEvent).where(
            AuditEvent.action == "donation.received", AuditEvent.org_id.in_([csr, unverified, unpublished, rejected])
        )
        assert db.scalars(received).all() == []


def test_donation_above_the_single_donation_ceiling_is_refused(client):
    _, org = _verified_published_ngo(client)
    over = client.post(f"/public/ngos/{org}/donations", json={**GOOD_DONATION, "amount": "1000000.01"})
    assert over.status_code == 422
    at_ceiling = client.post(f"/public/ngos/{org}/donations", json={**GOOD_DONATION, "amount": "1000000.00"})
    assert at_ceiling.status_code == 201, at_ceiling.text
    assert at_ceiling.json()["amount_minor"] == 100_000_000


def test_zero_or_negative_amount_rejected(client):
    _, org = _verified_published_ngo(client)
    for bad_amount in ("0", "-10.00"):
        r = client.post(f"/public/ngos/{org}/donations", json={**GOOD_DONATION, "amount": bad_amount})
        assert r.status_code in (422,)


def test_registered_donor_donation_is_linked_to_their_account_and_visible_in_their_history(client):
    _, org = _verified_published_ngo(client)
    donor_token = user_token(client, "donor@example.com")
    r = client.post(f"/public/ngos/{org}/donations", json=GOOD_DONATION, headers=auth(donor_token))
    assert r.status_code == 201, r.text

    mine = client.get("/me/donations", headers=auth(donor_token))
    assert mine.status_code == 200 and len(mine.json()) == 1

    other_donor = user_token(client, "other@example.com")
    assert client.get("/me/donations", headers=auth(other_donor)).json() == []


def test_donation_cannot_be_targeted_at_a_project_from_a_different_org(client):
    _, org_a = _verified_published_ngo(client)
    owner_b = user_token(client, "owner@other-ngo.org")
    org_b = _create_org(client, owner_b, name="Other Trust")
    project_b = client.post(
        f"/orgs/{org_b}/projects",
        json={"title": "Other Project", "summary": "Summary"},
        headers=auth(owner_b),
    ).json()

    r = client.post(f"/public/ngos/{org_a}/donations", json={**GOOD_DONATION, "project_id": project_b["id"]})
    assert r.status_code == 422


def test_donations_table_is_append_only(client):
    from sqlalchemy import text

    _, org = _verified_published_ngo(client)
    r = client.post(f"/public/ngos/{org}/donations", json=GOOD_DONATION)
    donation_id = r.json()["id"]
    with SessionLocal() as db:
        try:
            db.execute(text("UPDATE donations SET amount_minor = 1 WHERE id = :id"), {"id": donation_id})
            db.commit()
            assert False, "update should have been rejected by the append-only trigger"
        except Exception as exc:
            db.rollback()
            assert "append-only" in str(exc)
