"""Razorpay webhook authenticity (spec R38): only signed deliveries change payments or subscriptions."""

import hashlib
import hmac
import json

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditEvent, Campaign, Payment, RecurringDonation
from app.routers import payments
from tests.helpers import WEBHOOK_SECRET, auth, post_webhook, user_token
from tests.test_payments_receipts import _admin, _ngo_with_campaign

AMOUNT = 50_000


@pytest.fixture
def webhook_secret(monkeypatch):
    monkeypatch.setattr(payments, "RAZORPAY_WEBHOOK_SECRET", WEBHOOK_SECRET)


def _initiate(client) -> tuple[str, str, str]:
    donor = user_token(client, "donor@example.com")
    _, campaign_id = _ngo_with_campaign(client)
    r = client.post(
        "/payments/initiate",
        json={"campaign_id": campaign_id, "donor_name": "Demo Donor", "donor_email": "donor@example.com", "amount_minor": AMOUNT},
        headers=auth(donor),
    )
    assert r.status_code == 201, r.text
    return campaign_id, r.json()["payment_id"], r.json()["order_id"]


def _authorized(order_id: str) -> dict:
    return {"event": "payment.authorized", "payload": {"order_id": {"id": order_id}, "payment_id": {"id": "pay_1"}}}


def _failed(order_id: str) -> dict:
    return {"event": "payment.failed", "payload": {"order_id": {"id": order_id}, "error": {"description": "Card declined"}}}


def _state(payment_id: str, campaign_id: str) -> tuple[str, int, int]:
    with SessionLocal() as db:
        payment = db.get(Payment, payment_id)
        campaign = db.get(Campaign, campaign_id)
        return payment.status, campaign.donation_count, campaign.amount_raised


def test_unsigned_webhook_is_refused_and_changes_nothing(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)
    before = _state(payment_id, campaign_id)

    r = post_webhook(client, _authorized(order_id), secret=None)

    assert r.status_code == 401
    assert _state(payment_id, campaign_id) == before
    assert before[0] == "INITIATED"


def test_webhook_signed_with_another_secret_is_refused(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)
    before = _state(payment_id, campaign_id)

    r = post_webhook(client, _authorized(order_id), secret="not-the-webhook-secret")

    assert r.status_code == 401
    assert _state(payment_id, campaign_id) == before


def test_signature_for_a_different_body_is_refused(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)
    before = _state(payment_id, campaign_id)
    other_body = json.dumps(_authorized("order_someone_else")).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), other_body, hashlib.sha256).hexdigest()

    r = post_webhook(client, _authorized(order_id), signature=signature)

    assert r.status_code == 401
    assert _state(payment_id, campaign_id) == before


def test_non_ascii_signature_header_is_refused_not_an_error(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)
    before = _state(payment_id, campaign_id)

    r = client.post(
        "/payments/webhook",
        content=json.dumps(_authorized(order_id)).encode(),
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": b"\xe9" * 64},
    )

    assert r.status_code == 401
    assert _state(payment_id, campaign_id) == before


def test_webhook_is_refused_when_no_secret_is_configured(client, monkeypatch):
    monkeypatch.setattr(payments, "RAZORPAY_WEBHOOK_SECRET", None)
    campaign_id, payment_id, order_id = _initiate(client)
    before = _state(payment_id, campaign_id)

    r = post_webhook(client, _authorized(order_id))

    assert r.status_code == 503
    assert _state(payment_id, campaign_id) == before


def test_signed_authorization_completes_the_payment_and_credits_the_campaign(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)
    _, count, raised = _state(payment_id, campaign_id)

    r = post_webhook(client, _authorized(order_id))

    assert r.status_code == 200, r.text
    assert _state(payment_id, campaign_id) == ("COMPLETED", count + 1, raised + AMOUNT)


def test_signed_failure_does_not_undo_a_completed_payment(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)
    _, count, raised = _state(payment_id, campaign_id)
    assert post_webhook(client, _authorized(order_id)).status_code == 200

    assert post_webhook(client, _failed(order_id)).status_code == 200
    assert _state(payment_id, campaign_id) == ("COMPLETED", count + 1, raised + AMOUNT)

    # Before the guard, failed -> authorized credited the campaign a second time.
    assert post_webhook(client, _authorized(order_id)).status_code == 200
    assert _state(payment_id, campaign_id) == ("COMPLETED", count + 1, raised + AMOUNT)


def test_a_failed_attempt_can_still_be_completed_by_a_later_authorization(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)
    _, count, raised = _state(payment_id, campaign_id)

    assert post_webhook(client, _failed(order_id)).status_code == 200
    assert _state(payment_id, campaign_id) == ("FAILED", count, raised)

    assert post_webhook(client, _authorized(order_id)).status_code == 200
    assert _state(payment_id, campaign_id) == ("COMPLETED", count + 1, raised + AMOUNT)


def _recurring(client) -> tuple[str, str]:
    _, campaign_id = _ngo_with_campaign(client)
    r = client.post(
        "/payments/recurring/create",
        json={"campaign_id": campaign_id, "donor_name": "Demo Donor", "donor_email": "donor@example.com",
              "amount_minor": AMOUNT, "frequency": "MONTHLY"},
    )
    assert r.status_code == 201, r.text
    return campaign_id, r.json()["id"]


def test_subscription_events_need_a_signature_too(client, webhook_secret):
    _, recurring_id = _recurring(client)
    cancel = {"event": "subscription.cancelled", "payload": {"subscription": {"id": f"sub_{recurring_id}"}}}

    assert post_webhook(client, cancel, secret=None).status_code == 401
    with SessionLocal() as db:
        assert db.get(RecurringDonation, recurring_id).status == "ACTIVE"

    assert post_webhook(client, cancel).status_code == 200
    with SessionLocal() as db:
        assert db.get(RecurringDonation, recurring_id).status == "CANCELLED"


# --- Audit: every change the webhook makes is audited in the same transaction (CLAUDE.md). ---


def _webhook_audit(resource_id: str) -> list[AuditEvent]:
    with SessionLocal() as db:
        return list(db.scalars(
            select(AuditEvent)
            .where(AuditEvent.resource_id == resource_id, AuditEvent.action.like("%\\_by\\_gateway"))
            .order_by(AuditEvent.seq)
        ))


def _ngo_of(campaign_id: str) -> str:
    with SessionLocal() as db:
        return db.get(Campaign, campaign_id).ngo_id


def test_signed_authorization_is_audited(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)

    assert post_webhook(client, _authorized(order_id)).status_code == 200

    rows = _webhook_audit(payment_id)
    assert [r.action for r in rows] == ["payment.authorized_by_gateway"]
    row = rows[0]
    assert row.resource_type == "payment"
    assert row.actor_user_id is None
    assert row.org_id == _ngo_of(campaign_id)
    assert row.details == {
        "source": "razorpay_webhook",
        "event": "payment.authorized",
        "amount": AMOUNT,
        "gateway_payment_id": "pay_1",
        "previous_status": "INITIATED",
    }
    assert row.row_hash is not None


def test_a_replayed_authorization_writes_no_second_audit_row(client, webhook_secret):
    _, payment_id, order_id = _initiate(client)

    assert post_webhook(client, _authorized(order_id)).status_code == 200
    assert post_webhook(client, _authorized(order_id)).status_code == 200

    assert [r.action for r in _webhook_audit(payment_id)] == ["payment.authorized_by_gateway"]


def test_failure_is_audited_and_a_failure_that_changes_nothing_is_not(client, webhook_secret):
    campaign_id, payment_id, order_id = _initiate(client)

    assert post_webhook(client, _failed(order_id)).status_code == 200
    assert post_webhook(client, _authorized(order_id)).status_code == 200
    # Ignored: a completed payment stays completed, so there is nothing to audit.
    assert post_webhook(client, _failed(order_id)).status_code == 200

    rows = _webhook_audit(payment_id)
    assert [r.action for r in rows] == ["payment.failed_by_gateway", "payment.authorized_by_gateway"]
    failed = rows[0]
    assert failed.org_id == _ngo_of(campaign_id)
    assert failed.details == {
        "source": "razorpay_webhook",
        "event": "payment.failed",
        "amount": AMOUNT,
        "previous_status": "INITIATED",
        "error": "Card declined",
    }
    assert rows[1].details["previous_status"] == "FAILED"


def test_refused_webhooks_write_no_audit_rows(client, webhook_secret):
    _, payment_id, order_id = _initiate(client)

    assert post_webhook(client, _authorized(order_id), secret=None).status_code == 401
    assert post_webhook(client, _authorized(order_id), secret="not-the-webhook-secret").status_code == 401

    assert _webhook_audit(payment_id) == []


@pytest.mark.parametrize(
    ("event", "action", "status"),
    [
        ("subscription.paused", "recurring_donation.paused_by_gateway", "PAUSED"),
        ("subscription.cancelled", "recurring_donation.cancelled_by_gateway", "CANCELLED"),
        ("subscription.activated", "recurring_donation.activated_by_gateway", "ACTIVE"),
    ],
)
def test_subscription_changes_are_audited(client, webhook_secret, event, action, status):
    campaign_id, recurring_id = _recurring(client)
    body = {"event": event, "payload": {"subscription": {"id": f"sub_{recurring_id}"}}}

    assert post_webhook(client, body).status_code == 200

    with SessionLocal() as db:
        assert db.get(RecurringDonation, recurring_id).status == status
    rows = _webhook_audit(recurring_id)
    assert [r.action for r in rows] == [action]
    assert rows[0].resource_type == "recurring_donation"
    assert rows[0].actor_user_id is None
    assert rows[0].org_id == _ngo_of(campaign_id)
    assert rows[0].details == {
        "source": "razorpay_webhook",
        "event": event,
        "gateway_subscription_id": f"sub_{recurring_id}",
        "previous_status": "ACTIVE",
    }


def test_if_the_audit_row_cannot_be_written_the_change_is_not_saved(client, webhook_secret, monkeypatch):
    campaign_id, payment_id, order_id = _initiate(client)
    before = _state(payment_id, campaign_id)

    def audit_store_down(*args, **kwargs):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(payments, "record_audit", audit_store_down)

    assert post_webhook(client, _authorized(order_id)).status_code == 500
    assert _state(payment_id, campaign_id) == before


def test_webhook_audit_rows_keep_the_audit_chain_valid(client, webhook_secret):
    with SessionLocal() as db:
        start = (db.scalar(select(AuditEvent.seq).order_by(AuditEvent.seq.desc()).limit(1)) or 0) + 1
    _, _, order_id = _initiate(client)
    assert post_webhook(client, _failed(order_id)).status_code == 200
    assert post_webhook(client, _authorized(order_id)).status_code == 200
    admin = _admin(client)

    # Scoped by seq: other tests deliberately inject broken rows, and audit_events is never truncated.
    result = client.get(f"/admin/audit/verify?since_seq={start}", headers=auth(admin)).json()
    assert result["valid"] is True
    assert result["first_broken_seq"] is None
