"""The agreed delivery plan cannot be rewritten by the NGO (F40).

The NGO declares its delivery plan against the funder's confirmed commitment. From then
on it is the agreed plan: it cannot be replaced, and milestone progress only moves
forward (PENDING, IN_PROGRESS, COMPLETED), so reported work cannot be un-reported to
reopen the plan. Changes after agreement need a new agreement step that does not exist
yet, so they are refused with 409.
"""

from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditEvent, DeliveryMilestone
from tests.helpers import auth
from tests.test_receivables import _approved_proposal

PLAN = {"milestones": [
    {"title": "Survey all twelve borewells", "target_date": "2026-11-30", "amount_minor": 200000},
    {"title": "Rehabilitate pumps", "target_date": "2027-03-31", "amount_minor": 1000000},
]}
REWRITTEN_PLAN = {"milestones": [
    {"title": "Something else entirely", "target_date": "2028-01-01", "amount_minor": 1200000},
]}


def _declare(client, c) -> list[dict]:
    r = client.post(f"/ngo/proposals/{c['proposal']}/milestones", json=PLAN, headers=auth(c["ngo_token"]))
    assert r.status_code == 201, r.text
    return r.json()


def _patch(client, c, milestone_id: str, body: dict):
    return client.patch(f"/ngo/milestones/{milestone_id}", json=body, headers=auth(c["ngo_token"]))


def _milestone(milestone_id: str) -> DeliveryMilestone:
    with SessionLocal() as db:
        return db.get(DeliveryMilestone, milestone_id)


def _titles(client, c) -> list[str]:
    r = client.get(f"/proposals/{c['proposal']}/milestones", headers=auth(c["csr_token"]))
    assert r.status_code == 200, r.text
    return [m["title"] for m in r.json()["milestones"]]


def test_the_ngo_declares_its_plan_once_against_the_confirmed_commitment(client):
    c = _approved_proposal(client)
    created = _declare(client, c)
    assert [m["status"] for m in created] == ["PENDING", "PENDING"]
    assert _titles(client, c) == ["Survey all twelve borewells", "Rehabilitate pumps"]


def test_the_agreed_plan_cannot_be_replaced_even_before_work_starts(client):
    c = _approved_proposal(client)
    _declare(client, c)

    r = client.post(f"/ngo/proposals/{c['proposal']}/milestones", json=REWRITTEN_PLAN, headers=auth(c["ngo_token"]))
    assert r.status_code == 409, r.text
    assert "new agreement" in r.json()["detail"]
    assert _titles(client, c) == ["Survey all twelve borewells", "Rehabilitate pumps"]


def test_a_completed_milestone_cannot_go_back_to_pending(client):
    c = _approved_proposal(client)
    first = _declare(client, c)[0]["id"]
    assert _patch(client, c, first, {"status": "COMPLETED"}).status_code == 200

    for earlier in ("PENDING", "IN_PROGRESS"):
        r = _patch(client, c, first, {"status": earlier})
        assert r.status_code == 409, (earlier, r.text)
    assert _milestone(first).status == "COMPLETED"


def test_an_in_progress_milestone_cannot_go_back_to_pending(client):
    c = _approved_proposal(client)
    first = _declare(client, c)[0]["id"]
    assert _patch(client, c, first, {"status": "IN_PROGRESS"}).status_code == 200

    r = _patch(client, c, first, {"status": "PENDING"})
    assert r.status_code == 409, r.text
    assert _milestone(first).status == "IN_PROGRESS"


def test_a_refused_move_back_changes_nothing_else(client):
    c = _approved_proposal(client)
    first = _declare(client, c)[0]["id"]
    _patch(client, c, first, {"status": "COMPLETED", "evidence_url": "https://evidence.example/1"})

    r = _patch(client, c, first, {"status": "PENDING", "evidence_url": "https://evidence.example/forged"})
    assert r.status_code == 409, r.text
    assert _milestone(first).evidence_url == "https://evidence.example/1"


def test_the_reset_then_replace_attack_is_refused(client):
    """The exploit in F40: report work, reset every milestone to PENDING, post a new plan."""
    c = _approved_proposal(client)
    milestones = _declare(client, c)
    for m in milestones:
        assert _patch(client, c, m["id"], {"status": "COMPLETED"}).status_code == 200
    for m in milestones:
        assert _patch(client, c, m["id"], {"status": "PENDING"}).status_code == 409

    r = client.post(f"/ngo/proposals/{c['proposal']}/milestones", json=REWRITTEN_PLAN, headers=auth(c["ngo_token"]))
    assert r.status_code == 409, r.text
    assert _titles(client, c) == ["Survey all twelve borewells", "Rehabilitate pumps"]


def test_progress_still_moves_forward_and_evidence_can_be_added(client):
    c = _approved_proposal(client)
    first = _declare(client, c)[0]["id"]

    assert _patch(client, c, first, {"status": "IN_PROGRESS"}).status_code == 200
    assert _patch(client, c, first, {"status": "COMPLETED"}).status_code == 200
    completed_at = _milestone(first).completed_at
    assert completed_at is not None

    # Re-sending the current status to attach evidence is not a transition and keeps the
    # original completion time.
    r = _patch(client, c, first, {"status": "COMPLETED", "evidence_url": "https://evidence.example/1"})
    assert r.status_code == 200, r.text
    assert _milestone(first).evidence_url == "https://evidence.example/1"
    assert _milestone(first).completed_at == completed_at

    r = client.post(f"/csr/milestones/{first}/verify", headers=auth(c["csr_token"]))
    assert r.status_code == 200, r.text
    assert _milestone(first).status == "VERIFIED"


def test_a_pending_milestone_can_be_completed_directly(client):
    c = _approved_proposal(client)
    first = _declare(client, c)[0]["id"]
    assert _patch(client, c, first, {"status": "COMPLETED"}).status_code == 200


def test_milestone_updates_are_audited(client):
    c = _approved_proposal(client)
    first = _declare(client, c)[0]["id"]
    _patch(client, c, first, {"status": "IN_PROGRESS"})
    _patch(client, c, first, {"status": "PENDING"})  # refused, must leave no row

    with SessionLocal() as db:
        rows = db.scalars(
            select(AuditEvent)
            .where(AuditEvent.resource_id == first, AuditEvent.action == "delivery.milestone_updated")
            .order_by(AuditEvent.seq)
        ).all()
    assert [r.details["status"] for r in rows] == ["IN_PROGRESS"]
