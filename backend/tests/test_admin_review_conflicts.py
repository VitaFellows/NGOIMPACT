"""Self-org conflict checks on the admin actions that lacked them (F31, F32).

Every admin decision refuses a reviewer who belongs to the organization concerned
(app.deps.is_member). Dismissing a flagged re-verification, flagging one, and superseding
a CSR's shortlist are decisions too.
"""

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Organization, Shortlist
from tests.helpers import auth, login, make_platform_admin, user_token
from tests.test_admin_shortlist_oversight import _admin, _eligible_ngo, _published_opportunity


def _approved_flagged_org(client) -> tuple[str, str, str]:
    """An APPROVED NGO flagged for re-verification by an independent admin.

    Returns (owner_token, org_id, independent_admin_token).
    """
    owner = user_token(client, "owner@ngo.org")
    org = client.post("/orgs", json={"name": "Shanti Trust", "org_type": "NGO"}, headers=auth(owner)).json()["id"]
    admin = _admin(client)
    r = client.post(f"/admin/organizations/{org}/verification", json={"decision": "APPROVED"}, headers=auth(admin))
    assert r.status_code == 200, r.text
    r = client.post(f"/admin/organizations/{org}/request-review", json={"reason": "complaint"}, headers=auth(admin))
    assert r.status_code == 200, r.text
    return owner, org, admin


def _review_due_at(org_id: str):
    with SessionLocal() as db:
        return db.get(Organization, org_id).review_due_at


def _current_ngo_ids(opp_id: str) -> list[str]:
    with SessionLocal() as db:
        return db.scalar(
            select(Shortlist.ngo_ids).where(Shortlist.opportunity_id == opp_id, Shortlist.is_current == True)
        )


# --- F31: dismiss-review (and request-review) ------------------------------------------


def test_an_admin_cannot_dismiss_a_review_flagged_against_their_own_org(client):
    owner, org, _ = _approved_flagged_org(client)
    make_platform_admin("owner@ngo.org")

    r = client.post(f"/admin/organizations/{org}/dismiss-review", headers=auth(owner))
    assert r.status_code == 403, r.text
    assert _review_due_at(org) is not None


def test_an_independent_admin_can_still_dismiss_the_review(client):
    _, org, admin = _approved_flagged_org(client)
    r = client.post(f"/admin/organizations/{org}/dismiss-review", headers=auth(admin))
    assert r.status_code == 200, r.text
    assert _review_due_at(org) is None


def test_an_admin_cannot_flag_their_own_org_for_review(client):
    owner, org, admin = _approved_flagged_org(client)
    assert client.post(f"/admin/organizations/{org}/dismiss-review", headers=auth(admin)).status_code == 200
    make_platform_admin("owner@ngo.org")

    r = client.post(f"/admin/organizations/{org}/request-review", json={"reason": "renewal"}, headers=auth(owner))
    assert r.status_code == 403, r.text
    assert _review_due_at(org) is None


# --- F32: shortlist reorder ----------------------------------------------------------------


def test_an_admin_cannot_put_their_own_ngo_on_a_shortlist(client):
    csr_token, opp = _published_opportunity(client)
    own_token, own_ngo = _eligible_ngo(client, "owner1@ngo.org", "Shanti Trust")
    _, rival = _eligible_ngo(client, "owner2@ngo.org", "Other Trust")
    client.post("/csr/opportunities/shortlist", json={"opportunity_id": opp, "ngo_ids": [rival]}, headers=auth(csr_token))
    make_platform_admin("owner1@ngo.org")

    r = client.post(f"/admin/opportunities/{opp}/shortlist/reorder", json={"ngo_ids": [own_ngo]}, headers=auth(own_token))
    assert r.status_code == 403, r.text
    assert _current_ngo_ids(opp) == [rival]


def test_an_admin_whose_ngo_is_on_the_current_shortlist_cannot_reorder_it(client):
    csr_token, opp = _published_opportunity(client)
    own_token, own_ngo = _eligible_ngo(client, "owner1@ngo.org", "Shanti Trust")
    _, rival = _eligible_ngo(client, "owner2@ngo.org", "Other Trust")
    client.post(
        "/csr/opportunities/shortlist", json={"opportunity_id": opp, "ngo_ids": [own_ngo, rival]}, headers=auth(csr_token)
    )
    make_platform_admin("owner1@ngo.org")

    # Dropping the competitor while keeping their own NGO, or any other revision, is refused.
    r = client.post(f"/admin/opportunities/{opp}/shortlist/reorder", json={"ngo_ids": [own_ngo]}, headers=auth(own_token))
    assert r.status_code == 403, r.text
    r = client.post(f"/admin/opportunities/{opp}/shortlist/reorder", json={"ngo_ids": [rival]}, headers=auth(own_token))
    assert r.status_code == 403, r.text
    assert _current_ngo_ids(opp) == [own_ngo, rival]


def test_an_admin_from_the_csr_that_owns_the_opportunity_cannot_reorder(client):
    csr_token, opp = _published_opportunity(client)
    _, ngo1 = _eligible_ngo(client, "owner1@ngo.org", "Shanti Trust")
    _, ngo2 = _eligible_ngo(client, "owner2@ngo.org", "Other Trust")
    client.post("/csr/opportunities/shortlist", json={"opportunity_id": opp, "ngo_ids": [ngo1, ngo2]}, headers=auth(csr_token))
    make_platform_admin("lead@foundation.org")
    csr_admin = login(client, "lead@foundation.org")

    r = client.post(f"/admin/opportunities/{opp}/shortlist/reorder", json={"ngo_ids": [ngo2, ngo1]}, headers=auth(csr_admin))
    assert r.status_code == 403, r.text
    assert _current_ngo_ids(opp) == [ngo1, ngo2]


def test_an_independent_admin_can_still_reorder(client):
    csr_token, opp = _published_opportunity(client)
    _, ngo1 = _eligible_ngo(client, "owner1@ngo.org", "Shanti Trust")
    _, ngo2 = _eligible_ngo(client, "owner2@ngo.org", "Other Trust")
    client.post("/csr/opportunities/shortlist", json={"opportunity_id": opp, "ngo_ids": [ngo1, ngo2]}, headers=auth(csr_token))

    r = client.post(f"/admin/opportunities/{opp}/shortlist/reorder", json={"ngo_ids": [ngo2, ngo1]}, headers=auth(_admin(client)))
    assert r.status_code == 201, r.text
    assert _current_ngo_ids(opp) == [ngo2, ngo1]
