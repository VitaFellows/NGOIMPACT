"""CSR opportunity safeguards: platform verification before acting towards NGOs, an
explicit organisation for new opportunities, and a throttle on ranking runs."""

from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import AuditEvent, Opportunity
from tests.helpers import auth, user_token
from tests.test_admin_shortlist_oversight import OPPORTUNITY, _admin, _eligible_ngo, _verified_csr


def _csr(client, token, name="Acme Foundation") -> str:
    r = client.post("/orgs", json={"name": name, "org_type": "CSR"}, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _draft(client, token, **extra) -> str:
    r = client.post("/csr/opportunities", json={**OPPORTUNITY, **extra}, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()["id"]


# ------------------------------------------------------------------ F83: verification gate


def test_an_unverified_csr_can_draft_but_not_publish_or_shortlist(client):
    token = user_token(client, "lead@foundation.org")
    _csr(client, token)
    _, ngo = _eligible_ngo(client, "owner@ngo.org", "Shanti Trust")
    opp = _draft(client, token)

    r = client.post(f"/csr/opportunities/{opp}/publish", headers=auth(token))
    assert r.status_code == 409, r.text
    assert any("verified" in b for b in r.json()["detail"]["blockers"])

    r = client.post("/csr/opportunities/shortlist", json={"opportunity_id": opp, "ngo_ids": [ngo]}, headers=auth(token))
    assert r.status_code == 409, r.text

    with SessionLocal() as db:
        assert db.get(Opportunity, opp).status != "PUBLISHED"
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.resource_id == opp, AuditEvent.action == "opportunity.published")) == 0
    published = client.get("/csr/opportunities?status_filter=PUBLISHED", headers=auth(token)).json()
    assert opp not in [o["id"] for o in published]


def test_a_rejected_csr_cannot_publish(client):
    token = user_token(client, "lead@foundation.org")
    csr = _csr(client, token)
    r = client.post(f"/admin/organizations/{csr}/verification",
                    json={"decision": "REJECTED", "reason": "Could not confirm the CIN."}, headers=auth(_admin(client)))
    assert r.status_code == 200, r.text
    opp = _draft(client, token)

    assert client.post(f"/csr/opportunities/{opp}/publish", headers=auth(token)).status_code == 409


def test_once_verified_the_csr_can_publish_and_shortlist(client):
    token = user_token(client, "lead@foundation.org")
    csr = _csr(client, token)
    _, ngo = _eligible_ngo(client, "owner@ngo.org", "Shanti Trust")
    opp = _draft(client, token)
    assert client.post(f"/csr/opportunities/{opp}/publish", headers=auth(token)).status_code == 409

    r = client.post(f"/admin/organizations/{csr}/verification", json={"decision": "APPROVED"}, headers=auth(_admin(client)))
    assert r.status_code == 200, r.text

    assert client.post(f"/csr/opportunities/{opp}/publish", headers=auth(token)).status_code == 200
    r = client.post("/csr/opportunities/shortlist", json={"opportunity_id": opp, "ngo_ids": [ngo]}, headers=auth(token))
    assert r.status_code == 201, r.text


# ------------------------------------------------------------------ F87: which organisation


def test_a_manager_of_two_csr_orgs_must_say_which_one(client):
    victim = user_token(client, "manager@realfund.org")
    own = _csr(client, victim, "Real Fund")
    attacker = user_token(client, "attacker@evil.org")
    evil = _csr(client, attacker, "Evil Fund")
    r = client.post(f"/orgs/{evil}/members", json={"email": "manager@realfund.org", "role": "ADMIN"},
                    headers=auth(attacker))
    # 201 today; 202 once member adds stop revealing whether an account exists.
    assert r.status_code in (201, 202), r.text

    r = client.post("/csr/opportunities", json=OPPORTUNITY, headers=auth(victim))
    assert r.status_code == 422, r.text

    r = client.post("/csr/opportunities", json={**OPPORTUNITY, "org_id": own}, headers=auth(victim))
    assert r.status_code == 201, r.text
    assert r.json()["org_id"] == own
    # The attacker's organisation cannot read it.
    assert client.get(f"/csr/opportunities/{r.json()['id']}", headers=auth(attacker)).status_code == 404


def test_without_org_id_only_organisations_the_caller_manages_count(client):
    victim = user_token(client, "manager@realfund.org")
    own = _csr(client, victim, "Real Fund")
    attacker = user_token(client, "attacker@evil.org")
    evil = _csr(client, attacker, "Evil Fund")
    client.post(f"/orgs/{evil}/members", json={"email": "manager@realfund.org", "role": "MEMBER"}, headers=auth(attacker))

    r = client.post("/csr/opportunities", json=OPPORTUNITY, headers=auth(victim))
    assert r.status_code == 201, r.text
    assert r.json()["org_id"] == own


def test_org_id_must_be_a_csr_the_caller_manages(client):
    token = user_token(client, "lead@foundation.org")
    _csr(client, token)
    other = user_token(client, "other@fund.org")
    other_csr = _csr(client, other, "Other Fund")
    ngo = client.post("/orgs", json={"name": "My Trust", "org_type": "NGO"}, headers=auth(token)).json()["id"]

    assert client.post("/csr/opportunities", json={**OPPORTUNITY, "org_id": other_csr}, headers=auth(token)).status_code == 404
    assert client.post("/csr/opportunities", json={**OPPORTUNITY, "org_id": ngo}, headers=auth(token)).status_code == 422


def test_a_member_without_a_managing_role_cannot_create(client):
    owner = user_token(client, "owner@fund.org")
    csr = _csr(client, owner)
    user_token(client, "member@fund.org")
    client.post(f"/orgs/{csr}/members", json={"email": "member@fund.org", "role": "MEMBER"}, headers=auth(owner))
    from tests.helpers import login

    member = login(client, "member@fund.org")
    assert client.post("/csr/opportunities", json=OPPORTUNITY, headers=auth(member)).status_code == 403


def test_ngo_shortlist_view_covers_every_ngo_the_user_belongs_to(client):
    ngo_token, ngo = _eligible_ngo(client, "owner@ngo.org", "Shanti Trust")
    attacker = user_token(client, "attacker@evil.org")
    evil_ngo = client.post("/orgs", json={"name": "Evil Trust", "org_type": "NGO"}, headers=auth(attacker)).json()["id"]
    client.post(f"/orgs/{evil_ngo}/members", json={"email": "owner@ngo.org", "role": "ADMIN"}, headers=auth(attacker))

    csr_token, _ = _verified_csr(client, "lead@foundation.org", "Acme Foundation")
    opp = _draft(client, csr_token)
    client.post(f"/csr/opportunities/{opp}/publish", headers=auth(csr_token))
    r = client.post("/csr/opportunities/shortlist", json={"opportunity_id": opp, "ngo_ids": [ngo]}, headers=auth(csr_token))
    assert r.status_code == 201, r.text

    rows = client.get("/ngo/opportunities", headers=auth(ngo_token)).json()
    assert [(row["opportunity"]["id"], row["ngo_org_id"]) for row in rows] == [(opp, ngo)]
    assert client.get(f"/ngo/opportunities?org_id={evil_ngo}", headers=auth(ngo_token)).json() == []
    assert len(client.get(f"/ngo/opportunities?org_id={ngo}", headers=auth(ngo_token)).json()) == 1
    # Another NGO's view cannot be requested.
    assert client.get(f"/ngo/opportunities?org_id={ngo}", headers=auth(attacker)).status_code == 404


# ------------------------------------------------------------------ F23: ranking throttle


def _ranking_runs(opp: str) -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.resource_id == opp, AuditEvent.action == "opportunity.fit_scores_computed"))


def test_a_ranking_refresh_is_throttled_per_opportunity(client):
    token = user_token(client, "lead@foundation.org")
    _csr(client, token)
    opp = _draft(client, token)

    assert client.post(f"/csr/opportunities/{opp}/fit-scores/compute", headers=auth(token)).status_code == 200
    r = client.post(f"/csr/opportunities/{opp}/fit-scores/compute", headers=auth(token))
    assert r.status_code == 429
    assert r.headers.get("Retry-After")
    assert _ranking_runs(opp) == 1


def test_ranking_runs_are_capped_per_organisation(client, monkeypatch):
    monkeypatch.setattr("app.routers.opportunities.FIT_SCORE_RUNS_PER_ORG", 2)
    token = user_token(client, "lead@foundation.org")
    _csr(client, token)
    opps = [_draft(client, token) for _ in range(3)]

    assert client.post(f"/csr/opportunities/{opps[0]}/fit-scores/compute", headers=auth(token)).status_code == 200
    assert client.post(f"/csr/opportunities/{opps[1]}/fit-scores/compute", headers=auth(token)).status_code == 200
    assert client.post(f"/csr/opportunities/{opps[2]}/fit-scores/compute", headers=auth(token)).status_code == 429
    # A first look through GET counts against the same organisation budget.
    assert client.get(f"/csr/opportunities/{opps[2]}/fit-scores", headers=auth(token)).status_code == 429


def test_an_empty_ranking_is_cached_and_a_first_refresh_is_still_allowed(client):
    token = user_token(client, "lead@foundation.org")
    _csr(client, token)
    # One NGO that is not eligible, so the run records an eligibility result but no score.
    owner = user_token(client, "owner@ngo.org")
    client.post("/orgs", json={"name": "Unverified Trust", "org_type": "NGO"}, headers=auth(owner))
    opp = _draft(client, token)

    assert client.get(f"/csr/opportunities/{opp}/fit-scores", headers=auth(token)).json() == []
    assert client.get(f"/csr/opportunities/{opp}/fit-scores", headers=auth(token)).json() == []
    assert _ranking_runs(opp) == 1

    assert client.post(f"/csr/opportunities/{opp}/fit-scores/compute", headers=auth(token)).status_code == 200
    assert _ranking_runs(opp) == 2
