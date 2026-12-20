"""Campaign submission and admin review (F28, F29, F30, F46).

- Submitting a campaign for review takes OWNER/ADMIN of the NGO, like every other
  campaign write; non-members get 404.
- Approve, reject and request-changes apply the checks every other admin review applies:
  a reviewer cannot decide on a campaign of an organization they belong to, only a
  campaign in PENDING_REVIEW can be decided, and reject / request-changes need a reason.
- Every one of those state changes leaves an audit row, written in the same transaction,
  so the rows are read back here from the database.
"""

from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditEvent, Campaign, User
from tests.helpers import auth, login, make_platform_admin, user_token

GOOD_CAMPAIGN = {
    "title": "Restore twelve village borewells",
    "description": (
        "Twelve borewells across four villages have failed, leaving families walking "
        "four kilometres for water. This campaign funds their full rehabilitation."
    ),
    "mission": "Clean water for rural schools",
    "beneficiary_count": 4000,
    "beneficiary_description": "Families and school children across four villages.",
    "impact_statement": "Four thousand people gain year-round access to safe water.",
    "budget_total": 5_000_000,
    "duration_months": 9,
}


def _admin(client, email: str = "ops@platform.org") -> str:
    with SessionLocal() as db:
        registered = db.scalar(select(User).where(User.email == email)) is not None
    if not registered:
        user_token(client, email)
        make_platform_admin(email)
    return login(client, email)


def _ngo(client, email: str = "owner@ngo.org", name: str = "Shanti Trust") -> tuple[str, str]:
    token = user_token(client, email)
    r = client.post("/orgs", json={"name": name, "org_type": "NGO"}, headers=auth(token))
    assert r.status_code == 201, r.text
    return token, r.json()["id"]


def _draft(client, token: str) -> str:
    r = client.post("/ngo/campaigns", json=GOOD_CAMPAIGN, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _pending(client, token: str) -> str:
    campaign_id = _draft(client, token)
    r = client.post(f"/ngo/campaigns/{campaign_id}/submit-for-review", headers=auth(token))
    assert r.status_code == 200, r.text
    return campaign_id


def _add_member(client, owner_token: str, org_id: str, email: str, role: str) -> str:
    token = user_token(client, email)
    r = client.post(f"/orgs/{org_id}/members", json={"email": email, "role": role}, headers=auth(owner_token))
    assert r.status_code == 201, r.text
    return token


def _audit_rows(campaign_id: str, action: str) -> list[AuditEvent]:
    with SessionLocal() as db:
        return list(
            db.scalars(
                select(AuditEvent)
                .where(AuditEvent.resource_type == "campaign", AuditEvent.resource_id == campaign_id,
                       AuditEvent.action == action)
                .order_by(AuditEvent.seq)
            ).all()
        )


def _status(campaign_id: str) -> str:
    with SessionLocal() as db:
        return db.get(Campaign, campaign_id).status


def _user_id(email: str) -> str:
    with SessionLocal() as db:
        return db.scalar(select(User.id).where(User.email == email))


# --- F30: submission needs OWNER/ADMIN -------------------------------------------------


def test_a_plain_member_cannot_submit_a_campaign_for_review(client):
    owner, org = _ngo(client)
    campaign_id = _draft(client, owner)
    member = _add_member(client, owner, org, "member@ngo.org", "MEMBER")

    r = client.post(f"/ngo/campaigns/{campaign_id}/submit-for-review", headers=auth(member))
    assert r.status_code == 403, r.text
    assert _status(campaign_id) == "DRAFT"
    assert _audit_rows(campaign_id, "campaign.submitted_for_review") == []


def test_an_ngo_admin_can_submit_a_campaign_for_review(client):
    owner, org = _ngo(client)
    campaign_id = _draft(client, owner)
    ngo_admin = _add_member(client, owner, org, "admin@ngo.org", "ADMIN")

    r = client.post(f"/ngo/campaigns/{campaign_id}/submit-for-review", headers=auth(ngo_admin))
    assert r.status_code == 200, r.text
    assert _status(campaign_id) == "PENDING_REVIEW"


def test_a_non_member_gets_404_when_submitting(client):
    owner, _ = _ngo(client)
    campaign_id = _draft(client, owner)
    other, _ = _ngo(client, "owner@other.org", "Other Trust")

    r = client.post(f"/ngo/campaigns/{campaign_id}/submit-for-review", headers=auth(other))
    assert r.status_code == 404, r.text
    assert _status(campaign_id) == "DRAFT"


def test_a_campaign_already_in_review_cannot_be_submitted_again(client):
    owner, _ = _ngo(client)
    campaign_id = _pending(client, owner)
    r = client.post(f"/ngo/campaigns/{campaign_id}/submit-for-review", headers=auth(owner))
    assert r.status_code == 409, r.text


def test_submission_is_audited_in_the_same_transaction(client):
    owner, org = _ngo(client)
    campaign_id = _pending(client, owner)

    rows = _audit_rows(campaign_id, "campaign.submitted_for_review")
    assert len(rows) == 1
    assert rows[0].actor_user_id == _user_id("owner@ngo.org")
    assert rows[0].org_id == org
    assert rows[0].details == {"from": "DRAFT", "to": "PENDING_REVIEW"}
    assert rows[0].row_hash is not None


def test_a_campaign_edit_is_audited(client):
    owner, org = _ngo(client)
    campaign_id = _draft(client, owner)
    r = client.put(
        f"/ngo/campaigns/{campaign_id}", json={**GOOD_CAMPAIGN, "title": "Restore fourteen borewells"},
        headers=auth(owner),
    )
    assert r.status_code == 200, r.text
    rows = _audit_rows(campaign_id, "campaign.updated")
    assert len(rows) == 1 and rows[0].org_id == org


# --- F29 / F46: the admin decision checks -----------------------------------------------


def test_an_admin_who_belongs_to_the_ngo_cannot_approve_its_campaign(client):
    owner, _ = _ngo(client)
    campaign_id = _pending(client, owner)
    make_platform_admin("owner@ngo.org")

    r = client.post(f"/admin/campaigns/{campaign_id}/approve", headers=auth(owner))
    assert r.status_code == 403, r.text
    assert _status(campaign_id) == "PENDING_REVIEW"
    assert _audit_rows(campaign_id, "campaign.approved") == []


def test_an_admin_who_belongs_to_the_ngo_cannot_reject_or_request_changes(client):
    owner, _ = _ngo(client)
    campaign_id = _pending(client, owner)
    make_platform_admin("owner@ngo.org")

    body = {"decision": "REJECTED", "reason": "Not credible"}
    assert client.post(f"/admin/campaigns/{campaign_id}/reject", json=body, headers=auth(owner)).status_code == 403
    body = {"decision": "NEEDS_CHANGES", "reason": "Add a budget"}
    assert client.post(f"/admin/campaigns/{campaign_id}/request-changes", json=body, headers=auth(owner)).status_code == 403
    assert _status(campaign_id) == "PENDING_REVIEW"


def test_a_draft_cannot_be_approved_straight_to_live(client):
    owner, _ = _ngo(client)
    campaign_id = _draft(client, owner)
    admin = _admin(client)

    r = client.post(f"/admin/campaigns/{campaign_id}/approve", headers=auth(admin))
    assert r.status_code == 409, r.text
    assert _status(campaign_id) == "DRAFT"


def test_a_rejected_campaign_cannot_be_flipped_to_live(client):
    owner, _ = _ngo(client)
    campaign_id = _pending(client, owner)
    admin = _admin(client)
    r = client.post(
        f"/admin/campaigns/{campaign_id}/reject", json={"decision": "REJECTED", "reason": "Unverifiable claims"},
        headers=auth(admin),
    )
    assert r.status_code == 200, r.text

    second_admin = _admin(client, "ops2@platform.org")
    r = client.post(f"/admin/campaigns/{campaign_id}/approve", headers=auth(second_admin))
    assert r.status_code == 409, r.text
    assert _status(campaign_id) == "REJECTED"


def test_a_live_campaign_cannot_be_decided_again(client):
    owner, _ = _ngo(client)
    campaign_id = _pending(client, owner)
    admin = _admin(client)
    assert client.post(f"/admin/campaigns/{campaign_id}/approve", headers=auth(admin)).status_code == 200

    body = {"decision": "REJECTED", "reason": "Changed my mind"}
    assert client.post(f"/admin/campaigns/{campaign_id}/reject", json=body, headers=auth(admin)).status_code == 409
    assert client.post(f"/admin/campaigns/{campaign_id}/request-changes", json=body, headers=auth(admin)).status_code == 409
    assert client.post(f"/admin/campaigns/{campaign_id}/approve", headers=auth(admin)).status_code == 409
    assert _status(campaign_id) == "LIVE"


def test_reject_and_request_changes_require_a_reason(client):
    owner, _ = _ngo(client)
    campaign_id = _pending(client, owner)
    admin = _admin(client)

    for route in ("reject", "request-changes"):
        for reason in (None, "", "   "):
            r = client.post(
                f"/admin/campaigns/{campaign_id}/{route}", json={"decision": "x", "reason": reason},
                headers=auth(admin),
            )
            assert r.status_code == 422, (route, reason, r.text)
    assert _status(campaign_id) == "PENDING_REVIEW"


def test_non_admins_cannot_decide(client):
    owner, _ = _ngo(client)
    campaign_id = _pending(client, owner)
    outsider = user_token(client, "someone@example.org")
    assert client.post(f"/admin/campaigns/{campaign_id}/approve", headers=auth(outsider)).status_code == 403


def test_the_pending_queue_hides_campaigns_of_the_reviewers_own_ngo(client):
    owner, _ = _ngo(client)
    own_campaign = _pending(client, owner)
    other_owner, _ = _ngo(client, "owner@other.org", "Other Trust")
    other_campaign = _pending(client, other_owner)
    make_platform_admin("owner@ngo.org")

    ids = [c["id"] for c in client.get("/admin/campaigns/pending-review", headers=auth(owner)).json()]
    assert other_campaign in ids
    assert own_campaign not in ids


# --- F28: decisions are audited, in the same transaction ----------------------------------


def test_approval_is_audited(client):
    owner, org = _ngo(client)
    campaign_id = _pending(client, owner)
    admin = _admin(client)

    r = client.post(f"/admin/campaigns/{campaign_id}/approve", headers=auth(admin))
    assert r.status_code == 200, r.text
    assert _status(campaign_id) == "LIVE"

    rows = _audit_rows(campaign_id, "campaign.approved")
    assert len(rows) == 1
    assert rows[0].actor_user_id == _user_id("ops@platform.org")
    assert rows[0].org_id == org
    assert rows[0].details == {"from": "PENDING_REVIEW", "to": "LIVE"}

    exported = client.get("/admin/audit/export?action=campaign.approved", headers=auth(admin)).json()
    assert any(e["resource_id"] == campaign_id for e in exported)


def test_rejection_is_audited_with_its_reason(client):
    owner, org = _ngo(client)
    campaign_id = _pending(client, owner)
    admin = _admin(client)

    r = client.post(
        f"/admin/campaigns/{campaign_id}/reject", json={"decision": "REJECTED", "reason": "Unverifiable claims"},
        headers=auth(admin),
    )
    assert r.status_code == 200, r.text
    rows = _audit_rows(campaign_id, "campaign.rejected")
    assert len(rows) == 1
    assert rows[0].org_id == org
    assert rows[0].details == {"from": "PENDING_REVIEW", "to": "REJECTED", "reason": "Unverifiable claims"}


def test_change_request_is_audited_and_the_campaign_can_be_resubmitted(client):
    owner, org = _ngo(client)
    campaign_id = _pending(client, owner)
    admin = _admin(client)

    r = client.post(
        f"/admin/campaigns/{campaign_id}/request-changes", json={"decision": "NEEDS_CHANGES", "reason": "Add a budget"},
        headers=auth(admin),
    )
    assert r.status_code == 200, r.text
    rows = _audit_rows(campaign_id, "campaign.changes_requested")
    assert len(rows) == 1
    assert rows[0].details == {"from": "PENDING_REVIEW", "to": "CHANGES_REQUESTED", "reason": "Add a budget"}

    # The NGO edits and resubmits; the second submission is audited too.
    assert client.put(f"/ngo/campaigns/{campaign_id}", json=GOOD_CAMPAIGN, headers=auth(owner)).status_code == 200
    r = client.post(f"/ngo/campaigns/{campaign_id}/submit-for-review", headers=auth(owner))
    assert r.status_code == 200, r.text
    submissions = _audit_rows(campaign_id, "campaign.submitted_for_review")
    assert [s.details["from"] for s in submissions] == ["DRAFT", "CHANGES_REQUESTED"]
