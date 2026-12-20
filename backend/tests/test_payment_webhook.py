"""Razorpay webhook authenticity (spec R38): only signed deliveries change payments or subscriptions."""

import hashlib
import hmac
import json

import pytest

from app.db import SessionLocal
from app.models import Campaign, Payment, RecurringDonation
from app.routers import payments
from tests.helpers import WEBHOOK_SECRET, auth, post_webhook, user_token
from tests.test_payments_receipts import _ngo_with_campaign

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


def test_subscription_events_need_a_signature_too(client, webhook_secret):
    _, campaign_id = _ngo_with_campaign(client)
    r = client.post(
        "/payments/recurring/create",
        json={"campaign_id": campaign_id, "donor_name": "Demo Donor", "donor_email": "donor@example.com",
              "amount_minor": AMOUNT, "frequency": "MONTHLY"},
    )
    assert r.status_code == 201, r.text
    recurring_id = r.json()["id"]
    cancel = {"event": "subscription.cancelled", "payload": {"subscription": {"id": f"sub_{recurring_id}"}}}

    assert post_webhook(client, cancel, secret=None).status_code == 401
    with SessionLocal() as db:
        assert db.get(RecurringDonation, recurring_id).status == "ACTIVE"

    assert post_webhook(client, cancel).status_code == 200
    with SessionLocal() as db:
        assert db.get(RecurringDonation, recurring_id).status == "CANCELLED"
