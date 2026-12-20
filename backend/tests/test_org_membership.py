"""Leaving an org, the org-creation limit, and the public NGO list on /orgs (F7, F37, F44, F24)."""

from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditEvent, Membership, User
from app.routers.orgs import ORG_CREATE_LIMIT
from tests.helpers import auth, login, make_platform_admin, register, user_token


def _create_org(client, token, name="Shanti Trust", org_type="NGO"):
    r = client.post("/orgs", json={"name": name, "org_type": org_type}, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _add(client, token, org_id, email, role="MEMBER"):
    r = client.post(f"/orgs/{org_id}/members", json={"email": email, "role": role}, headers=auth(token))
    assert r.status_code == 202, r.text


def _membership_id(email, org_id):
    with SessionLocal() as db:
        user_id = db.scalar(select(User.id).where(User.email == email))
        return db.scalar(select(Membership.id).where(Membership.user_id == user_id, Membership.org_id == org_id))


def _audit_rows(resource_id, action):
    with SessionLocal() as db:
        return db.scalars(
            select(AuditEvent).where(AuditEvent.resource_id == resource_id, AuditEvent.action == action)
        ).all()


def test_member_can_leave_and_then_has_no_access(client):
    owner = user_token(client, "owner@ngo.org")
    member = user_token(client, "member@ngo.org")
    org = _create_org(client, owner)
    _add(client, owner, org, "member@ngo.org")
    membership_id = _membership_id("member@ngo.org", org)

    assert client.delete(f"/orgs/{org}/members/me", headers=auth(member)).status_code == 204

    assert client.get(f"/orgs/{org}", headers=auth(member)).status_code == 404
    assert [o["id"] for o in client.get("/orgs", headers=auth(member)).json()] == []
    emails = [m["email"] for m in client.get(f"/orgs/{org}/members", headers=auth(owner)).json()]
    assert emails == ["owner@ngo.org"]
    [row] = _audit_rows(membership_id, "org.member_left")
    assert row.org_id == org and row.details == {"role": "MEMBER"}


def test_last_owner_cannot_leave_and_nothing_is_audited(client):
    owner = user_token(client, "owner@ngo.org")
    org = _create_org(client, owner)
    membership_id = _membership_id("owner@ngo.org", org)

    r = client.delete(f"/orgs/{org}/members/me", headers=auth(owner))
    assert r.status_code == 409
    assert "only owner" in r.json()["detail"]
    assert client.get(f"/orgs/{org}", headers=auth(owner)).status_code == 200
    assert _audit_rows(membership_id, "org.member_left") == []


def test_an_owner_can_leave_while_another_owner_remains(client):
    first = user_token(client, "first@ngo.org")
    second = user_token(client, "second@ngo.org")
    org = _create_org(client, first)
    _add(client, first, org, "second@ngo.org", role="OWNER")

    assert client.delete(f"/orgs/{org}/members/me", headers=auth(first)).status_code == 204
    # The remaining owner is now the last one.
    assert client.delete(f"/orgs/{org}/members/me", headers=auth(second)).status_code == 409


def test_leaving_an_org_you_are_not_in_is_not_found(client):
    owner = user_token(client, "owner@ngo.org")
    outsider = user_token(client, "outsider@x.org")
    org = _create_org(client, owner)
    assert client.delete(f"/orgs/{org}/members/me", headers=auth(outsider)).status_code == 404
    assert client.delete("/orgs/no-such-org/members/me", headers=auth(outsider)).status_code == 404


def test_admin_granting_owner_is_refused_whether_or_not_the_email_exists(client):
    owner = user_token(client, "owner@ngo.org")
    user_token(client, "admin@ngo.org")
    register(client, "known@x.org")
    org = _create_org(client, owner)
    _add(client, owner, org, "admin@ngo.org", role="ADMIN")
    admin = login(client, "admin@ngo.org")
    url = f"/orgs/{org}/members"
    known = client.post(url, json={"email": "known@x.org", "role": "OWNER"}, headers=auth(admin))
    unknown = client.post(url, json={"email": "nobody@x.org", "role": "OWNER"}, headers=auth(admin))
    assert known.status_code == unknown.status_code == 403
    assert known.json() == unknown.json()


def test_org_creation_is_limited_per_user(client):
    alice = user_token(client, "alice@ngo.org")
    bob = user_token(client, "bob@ngo.org")
    for i in range(ORG_CREATE_LIMIT):
        _create_org(client, alice, name=f"Alice Org {i}")
    r = client.post("/orgs", json={"name": "One too many", "org_type": "NGO"}, headers=auth(alice))
    assert r.status_code == 429
    _create_org(client, bob, name="Bob Org")


def _approve(client, org_id, reason):
    user_token(client, "ops@platform.org")
    make_platform_admin("ops@platform.org")
    admin = login(client, "ops@platform.org")
    r = client.post(
        f"/admin/organizations/{org_id}/verification",
        json={"decision": "APPROVED", "reason": reason},
        headers=auth(admin),
    )
    assert r.status_code == 200, r.text


def _save_profile(client, token, org_id):
    r = client.put(
        f"/orgs/{org_id}/profile",
        json={"mission": "Water for all", "sectors": ["Water"], "geographies": ["Odisha"]},
        headers=auth(token),
    )
    assert r.status_code == 200, r.text


def test_org_public_ngo_list_has_only_verified_published_ngos_and_no_reviewer_notes(client):
    published_owner = user_token(client, "pub@ngo.org")
    published = _create_org(client, published_owner, name="Published Trust")
    _save_profile(client, published_owner, published)
    _approve(client, published, "Internal reviewer note: checked by phone")
    assert client.post(f"/orgs/{published}/profile/publish", headers=auth(published_owner)).status_code == 200

    hidden_owner = user_token(client, "hidden@ngo.org")
    hidden = _create_org(client, hidden_owner, name="Unpublished Trust")
    _save_profile(client, hidden_owner, hidden)
    client.post(
        f"/admin/organizations/{hidden}/verification",
        json={"decision": "APPROVED", "reason": "Another internal note"},
        headers=auth(login(client, "ops@platform.org")),
    )

    pending_owner = user_token(client, "pending@ngo.org")
    _create_org(client, pending_owner, name="Pending Trust")

    caller = user_token(client, "donor@example.org")
    r = client.get("/orgs/public/ngos", headers=auth(caller))
    assert r.status_code == 200
    assert [n["name"] for n in r.json()] == ["Published Trust"]
    assert "verification_reason" not in r.json()[0]
    assert "internal" not in r.text.lower()
