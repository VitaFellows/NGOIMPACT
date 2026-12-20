"""Public campaign routes show only public campaigns, and never the reviewer's notes.

A campaign is public when it is LIVE and its NGO is verified with a published profile
(app.domain.visibility). Anything else is a 404 on the public routes, and a status_filter
asking for a non-public status is refused. The NGO's own routes keep showing its campaigns,
notes included.
"""

from tests.campaign_fixtures import campaign as _campaign
from tests.campaign_fixtures import ngo as _ngo
from tests.helpers import auth

PUBLIC_ROUTES = ("", "/milestones", "/donation-types", "/impact")


def test_listing_refuses_non_public_status_filters(client):
    _, org_id = _ngo(client)
    live = _campaign(org_id)
    for status in ("DRAFT", "PENDING_REVIEW", "REJECTED", "CHANGES_REQUESTED"):
        _campaign(org_id, status=status, admin_notes="internal note", rejection_reason="internal reason")
        r = client.get("/campaigns", params={"status_filter": status})
        assert r.status_code == 422, status

    listed = client.get("/campaigns").json()
    assert [c["id"] for c in listed] == [live]
    assert client.get("/campaigns", params={"status_filter": "LIVE"}).json() == listed


def test_public_list_and_detail_never_carry_reviewer_notes(client):
    _, org_id = _ngo(client)
    # A campaign that was sent back, then approved: the reviewer's text is still on the row.
    campaign_id = _campaign(org_id, admin_notes="Budget looks padded", rejection_reason="Docs mismatch")

    detail = client.get(f"/campaigns/{campaign_id}")
    assert detail.status_code == 200, detail.text
    listed = client.get("/campaigns").json()
    for body in (detail.json(), listed[0]):
        assert "admin_notes" not in body
        assert "rejection_reason" not in body
        assert "Budget looks padded" not in str(body) and "Docs mismatch" not in str(body)


def test_ngo_still_sees_reviewer_notes_on_its_own_route(client):
    token, org_id = _ngo(client)
    campaign_id = _campaign(org_id, status="CHANGES_REQUESTED", admin_notes="Add a budget breakdown")

    r = client.get(f"/ngo/campaigns/{campaign_id}", headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.json()["admin_notes"] == "Add a budget breakdown"


def test_non_live_campaign_is_404_on_every_public_route(client):
    _, org_id = _ngo(client)
    for status in ("DRAFT", "PENDING_REVIEW", "REJECTED", "CHANGES_REQUESTED"):
        campaign_id = _campaign(org_id, status=status)
        for suffix in PUBLIC_ROUTES:
            assert client.get(f"/campaigns/{campaign_id}{suffix}").status_code == 404, (status, suffix)


def test_live_campaign_of_a_non_public_ngo_is_404_on_every_public_route(client):
    _, org_id = _ngo(client, public=False)
    campaign_id = _campaign(org_id)
    for suffix in PUBLIC_ROUTES:
        assert client.get(f"/campaigns/{campaign_id}{suffix}").status_code == 404, suffix
    assert client.get("/campaigns").json() == []


def test_live_campaign_of_a_public_ngo_is_served_on_every_public_route(client):
    _, org_id = _ngo(client)
    campaign_id = _campaign(org_id)
    for suffix in PUBLIC_ROUTES:
        assert client.get(f"/campaigns/{campaign_id}{suffix}").status_code == 200, suffix
