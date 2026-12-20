"""Recurring donations: only the donor who set one up, or a platform admin, may pause, resume or cancel it."""

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditEvent, RecurringDonation
from app.routers import payments
from tests.helpers import auth, user_token
from tests.test_payments_receipts import _admin, _ngo_with_campaign

ACTIONS = ("pause", "resume", "cancel")


def _create(client, campaign_id: str, token: str | None = None, email: str = "donor@example.com") -> str:
    r = client.post(
        "/payments/recurring/create",
        json={"campaign_id": campaign_id, "donor_name": "Demo Donor", "donor_email": email,
              "amount_minor": 50_000, "frequency": "MONTHLY"},
        headers=auth(token) if token else {},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _status(recurring_id: str) -> str:
    with SessionLocal() as db:
        return db.get(RecurringDonation, recurring_id).status


def _set_status(recurring_id: str, status: str) -> None:
    with SessionLocal() as db:
        db.get(RecurringDonation, recurring_id).status = status
        db.commit()


# The status each action accepts, so a refusal is about access, not about the state machine.
READY_FOR = {"pause": "ACTIVE", "resume": "PAUSED", "cancel": "ACTIVE"}


def test_create_links_the_subscription_to_the_signed_in_donor(client):
    donor = user_token(client, "donor@example.com")
    _, campaign_id = _ngo_with_campaign(client)

    recurring_id = _create(client, campaign_id, donor)

    me = client.get("/auth/me", headers=auth(donor)).json()
    with SessionLocal() as db:
        assert db.get(RecurringDonation, recurring_id).donor_user_id == me["id"]


@pytest.mark.parametrize("action", ACTIONS)
def test_anonymous_callers_are_refused(client, action):
    donor = user_token(client, "donor@example.com")
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, donor)
    _set_status(recurring_id, READY_FOR[action])

    r = client.post(f"/payments/recurring/{recurring_id}/{action}")

    assert r.status_code == 401
    assert _status(recurring_id) == READY_FOR[action]


@pytest.mark.parametrize("action", ACTIONS)
def test_another_user_gets_404_and_changes_nothing(client, action):
    donor = user_token(client, "donor@example.com")
    stranger = user_token(client, "stranger@example.com")
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, donor)
    _set_status(recurring_id, READY_FOR[action])

    r = client.post(f"/payments/recurring/{recurring_id}/{action}", headers=auth(stranger))

    assert r.status_code == 404
    assert _status(recurring_id) == READY_FOR[action]
    # Same answer as an id that does not exist, so ids reveal nothing.
    unknown = client.post(f"/payments/recurring/00000000-0000-0000-0000-000000000000/{action}", headers=auth(stranger))
    assert unknown.status_code == 404
    assert r.json() == unknown.json()


def test_the_donor_can_pause_resume_and_cancel(client):
    donor = user_token(client, "donor@example.com")
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, donor)

    paused = client.post(f"/payments/recurring/{recurring_id}/pause", headers=auth(donor))
    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == "PAUSED"

    resumed = client.post(f"/payments/recurring/{recurring_id}/resume", headers=auth(donor))
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "ACTIVE"

    cancelled = client.post(f"/payments/recurring/{recurring_id}/cancel", headers=auth(donor))
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"

    me = client.get("/auth/me", headers=auth(donor)).json()
    with SessionLocal() as db:
        audit = db.scalar(select(AuditEvent).where(
            AuditEvent.action == "recurring_donation.cancelled", AuditEvent.resource_id == recurring_id))
        assert audit is not None and audit.actor_user_id == me["id"]


def test_the_state_rules_still_apply_to_the_donor(client):
    donor = user_token(client, "donor@example.com")
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, donor)

    assert client.post(f"/payments/recurring/{recurring_id}/resume", headers=auth(donor)).status_code == 409
    assert client.post(f"/payments/recurring/{recurring_id}/cancel", headers=auth(donor)).status_code == 200
    assert client.post(f"/payments/recurring/{recurring_id}/cancel", headers=auth(donor)).status_code == 409


def test_a_matching_email_is_not_proof_of_ownership(client):
    """Emails are unverified: registering with a donor's address must not grant control."""
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, token=None, email="donor@example.com")
    same_email = user_token(client, "donor@example.com")

    r = client.post(f"/payments/recurring/{recurring_id}/cancel", headers=auth(same_email))

    assert r.status_code == 404
    assert _status(recurring_id) == "ACTIVE"


def test_a_platform_admin_can_manage_a_subscription_made_without_an_account(client):
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, token=None)
    admin = _admin(client)

    assert client.post(f"/payments/recurring/{recurring_id}/pause", headers=auth(admin)).status_code == 200
    assert client.post(f"/payments/recurring/{recurring_id}/resume", headers=auth(admin)).status_code == 200
    assert client.post(f"/payments/recurring/{recurring_id}/cancel", headers=auth(admin)).status_code == 200
    assert _status(recurring_id) == "CANCELLED"

    admin_id = client.get("/auth/me", headers=auth(admin)).json()["id"]
    with SessionLocal() as db:
        audit = db.scalar(select(AuditEvent).where(
            AuditEvent.action == "recurring_donation.cancelled", AuditEvent.resource_id == recurring_id))
        assert audit is not None and audit.actor_user_id == admin_id


# --- Audit: pause and resume are audited in the same transaction, like cancel (CLAUDE.md). ---

MANUAL_ACTIONS = ("recurring_donation.paused", "recurring_donation.resumed", "recurring_donation.cancelled")


def _audit_rows(recurring_id: str) -> list[AuditEvent]:
    with SessionLocal() as db:
        return list(db.scalars(
            select(AuditEvent)
            .where(AuditEvent.resource_id == recurring_id, AuditEvent.action.in_(MANUAL_ACTIONS))
            .order_by(AuditEvent.seq)
        ))


def test_pause_and_resume_are_audited_with_the_donor_as_actor(client):
    donor = user_token(client, "donor@example.com")
    ngo_org, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, donor)
    donor_id = client.get("/auth/me", headers=auth(donor)).json()["id"]

    assert client.post(f"/payments/recurring/{recurring_id}/pause", headers=auth(donor)).status_code == 200
    assert client.post(f"/payments/recurring/{recurring_id}/resume", headers=auth(donor)).status_code == 200

    rows = _audit_rows(recurring_id)
    assert [r.action for r in rows] == ["recurring_donation.paused", "recurring_donation.resumed"]
    for row in rows:
        assert row.resource_type == "recurring_donation"
        assert row.actor_user_id == donor_id
        assert row.org_id == ngo_org
        assert row.details == {"subscription_id": f"sub_{recurring_id}"}
        assert row.row_hash is not None


def test_an_admin_pause_and_resume_are_audited_with_the_admin_as_actor(client):
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, token=None)
    admin = _admin(client)
    admin_id = client.get("/auth/me", headers=auth(admin)).json()["id"]

    assert client.post(f"/payments/recurring/{recurring_id}/pause", headers=auth(admin)).status_code == 200
    assert client.post(f"/payments/recurring/{recurring_id}/resume", headers=auth(admin)).status_code == 200

    rows = _audit_rows(recurring_id)
    assert [r.action for r in rows] == ["recurring_donation.paused", "recurring_donation.resumed"]
    assert all(r.actor_user_id == admin_id for r in rows)


def test_refused_pause_and_resume_write_no_audit_rows(client):
    donor = user_token(client, "donor@example.com")
    stranger = user_token(client, "stranger@example.com")
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, donor)

    assert client.post(f"/payments/recurring/{recurring_id}/pause").status_code == 401
    assert client.post(f"/payments/recurring/{recurring_id}/pause", headers=auth(stranger)).status_code == 404
    # Not paused, so resume is refused by the state rules.
    assert client.post(f"/payments/recurring/{recurring_id}/resume", headers=auth(donor)).status_code == 409

    assert _audit_rows(recurring_id) == []


@pytest.mark.parametrize(("action", "ready"), [("pause", "ACTIVE"), ("resume", "PAUSED")])
def test_if_the_audit_row_cannot_be_written_the_change_is_not_saved(client, monkeypatch, action, ready):
    donor = user_token(client, "donor@example.com")
    _, campaign_id = _ngo_with_campaign(client)
    recurring_id = _create(client, campaign_id, donor)
    _set_status(recurring_id, ready)

    def audit_store_down(*args, **kwargs):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(payments, "record_audit", audit_store_down)

    assert client.post(f"/payments/recurring/{recurring_id}/{action}", headers=auth(donor)).status_code == 500
    assert _status(recurring_id) == ready
