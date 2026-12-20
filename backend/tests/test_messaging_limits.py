"""Messaging abuse and privacy: per-user write limits, bounded reads, who a thread is
filed under, and what a funder sees before the platform pre-screen."""

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Conversation, ConversationMessage, User
from tests.helpers import auth, login, make_platform_admin, register, user_token
from tests.test_inbox import _conversation


def _staff(client, email="ops@platform.org"):
    user_token(client, email)
    make_platform_admin(email)
    return login(client, email)


def _org(client, token, name, org_type="NGO"):
    r = client.post("/orgs", json={"name": name, "org_type": org_type}, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _open(client, token, subject="Question", message="Hello.", **extra):
    return client.post("/conversations", json={"subject": subject, "message": message, **extra}, headers=auth(token))


# ------------------------------------------------------------------ F22: who a thread is filed under


def test_a_donor_added_to_someone_elses_ngo_still_writes_to_staff_privately(client):
    attacker = user_token(client, "attacker@evil.org")
    attacker_ngo = _org(client, attacker, "Evil Trust")
    register(client, "asha@example.org", "Asha R")
    donor = login(client, "asha@example.org")
    # Nobody asks the donor before adding them.
    r = client.post(f"/orgs/{attacker_ngo}/members", json={"email": "asha@example.org", "role": "ADMIN"},
                    headers=auth(attacker))
    # 201 today; 202 once member adds stop revealing whether an account exists.
    assert r.status_code in (201, 202), r.text
    admin = _staff(client)

    r = _open(client, donor, "My refund", "My card was charged twice.")
    assert r.status_code == 201, r.text
    assert r.json()["kind"] == "DONOR_ADMIN"
    assert r.json()["org_id"] is None
    convo = r.json()["id"]

    # The NGO the donor was added to sees nothing of it.
    assert client.get("/conversations", headers=auth(attacker)).json() == []
    assert client.get("/inbox", headers=auth(attacker)).json() == []
    assert client.get(f"/conversations/{convo}/messages", headers=auth(attacker)).status_code == 404
    assert client.get(f"/conversations/{convo}", headers=auth(attacker)).status_code == 404
    # Staff do.
    assert [c["id"] for c in client.get("/conversations", headers=auth(admin)).json()] == [convo]


def test_a_donor_added_to_an_ngo_can_still_message_another_ngo_as_a_donor(client):
    attacker = user_token(client, "attacker@evil.org")
    attacker_ngo = _org(client, attacker, "Evil Trust")
    target_owner = user_token(client, "owner@ngo.org")
    target_ngo = _org(client, target_owner, "Shanti Trust")
    donor = user_token(client, "asha@example.org")
    client.post(f"/orgs/{attacker_ngo}/members", json={"email": "asha@example.org", "role": "MEMBER"},
                headers=auth(attacker))

    r = _open(client, donor, target_org_id=target_ngo)
    assert r.status_code == 201, r.text
    assert r.json()["kind"] == "DONOR_NGO"
    assert client.get("/conversations", headers=auth(attacker)).json() == []


def test_writing_on_behalf_of_an_organisation_is_explicit(client):
    owner = user_token(client, "owner@ngo.org")
    ngo = _org(client, owner, "Shanti Trust")

    as_self = _open(client, owner, "Personal question")
    as_org = _open(client, owner, "Verification", as_org_id=ngo)

    assert as_self.json()["kind"] == "DONOR_ADMIN"
    assert as_org.json()["kind"] == "ADMIN_ORG" and as_org.json()["org_id"] == ngo


def test_cannot_write_on_behalf_of_an_organisation_you_do_not_belong_to(client):
    other = user_token(client, "other@ngo.org")
    other_ngo = _org(client, other, "Other Trust")
    outsider = user_token(client, "outsider@example.org")

    assert _open(client, outsider, as_org_id=other_ngo).status_code == 404
    assert _open(client, outsider, as_org_id="00000000-0000-0000-0000-000000000000").status_code == 404


def test_an_individual_bookkeeping_org_is_not_a_sender_identity(client):
    donor = user_token(client, "asha@example.org")
    individual = _org(client, donor, "Asha R", org_type="INDIVIDUAL")
    assert _open(client, donor, as_org_id=individual).status_code == 422


def test_staff_reach_an_organisation_with_org_id_alone(client):
    owner = user_token(client, "owner@ngo.org")
    ngo = _org(client, owner, "Shanti Trust")
    admin = _staff(client)
    assert _open(client, admin, org_id=ngo, as_org_id=ngo).status_code == 422


# ------------------------------------------------------------------ write limits


def test_new_threads_are_capped_per_user(client, monkeypatch):
    monkeypatch.setattr("app.routers.conversations.NEW_THREADS_PER_HOUR", 3)
    donor = user_token(client, "asha@example.org")

    for i in range(3):
        assert _open(client, donor, f"Thread {i}").status_code == 201
    r = _open(client, donor, "One too many")
    assert r.status_code == 429
    assert r.headers.get("Retry-After")

    with SessionLocal() as db:
        assert len(db.scalars(select(Conversation)).all()) == 3
    # Another user is unaffected.
    assert _open(client, user_token(client, "ravi@example.org"), "Mine").status_code == 201


def test_messages_are_capped_per_user_across_new_and_existing_threads(client, monkeypatch):
    monkeypatch.setattr("app.routers.conversations.MESSAGES_PER_HOUR", 3)
    donor = user_token(client, "asha@example.org")

    convo = _open(client, donor).json()["id"]  # message 1
    assert client.post(f"/conversations/{convo}/messages", json={"content": "2"}, headers=auth(donor)).status_code == 201
    assert client.post(f"/conversations/{convo}/messages", json={"content": "3"}, headers=auth(donor)).status_code == 201
    assert client.post(f"/conversations/{convo}/messages", json={"content": "4"}, headers=auth(donor)).status_code == 429
    assert _open(client, donor, "Another").status_code == 429

    with SessionLocal() as db:
        assert len(db.scalars(select(ConversationMessage)).all()) == 3


def test_posting_into_an_open_thread_through_open_conversation_counts_too(client, monkeypatch):
    monkeypatch.setattr("app.routers.conversations.MESSAGES_PER_HOUR", 2)
    owner = user_token(client, "owner@ngo.org")
    ngo = _org(client, owner, "Shanti Trust")
    donor = user_token(client, "asha@example.org")

    assert _open(client, donor, target_org_id=ngo).status_code == 201
    assert _open(client, donor, target_org_id=ngo).status_code == 201  # reuses the open thread
    assert _open(client, donor, target_org_id=ngo).status_code == 429


def test_staff_have_a_higher_ceiling(client, monkeypatch):
    monkeypatch.setattr("app.routers.conversations.MESSAGES_PER_HOUR", 1)
    monkeypatch.setattr("app.routers.conversations.STAFF_MESSAGES_PER_HOUR", 3)
    donor = user_token(client, "asha@example.org")
    admin = _staff(client)
    convo = _open(client, donor).json()["id"]

    for i in range(3):
        r = client.post(f"/conversations/{convo}/messages", json={"content": f"Reply {i}"}, headers=auth(admin))
        assert r.status_code == 201, r.text
    assert client.post(f"/conversations/{convo}/messages", json={"content": "x"}, headers=auth(admin)).status_code == 429


# ------------------------------------------------------------------ bounded reads


def test_conversation_list_is_paged_newest_first(client):
    donor = user_token(client, "asha@example.org")
    ids = [_open(client, donor, f"Thread {i}").json()["id"] for i in range(5)]

    first = client.get("/conversations?limit=2", headers=auth(donor)).json()
    second = client.get("/conversations?limit=2&offset=2", headers=auth(donor)).json()
    assert [c["id"] for c in first] == ids[::-1][:2]
    assert [c["id"] for c in second] == ids[::-1][2:4]
    assert client.get("/conversations?limit=1000", headers=auth(donor)).status_code == 422


def test_one_conversation_can_be_fetched_by_its_participants_only(client):
    donor = user_token(client, "asha@example.org")
    convo = _open(client, donor, "Mine").json()["id"]

    r = client.get(f"/conversations/{convo}", headers=auth(donor))
    assert r.status_code == 200 and r.json()["my_side"] == "DONOR"
    assert client.get(f"/conversations/{convo}", headers=auth(user_token(client, "ravi@example.org"))).status_code == 404


def test_messages_are_returned_latest_page_first_and_can_be_paged_back(client):
    donor = user_token(client, "asha@example.org")
    convo = _open(client, donor, "Long thread", "m0").json()["id"]
    for i in range(1, 6):
        client.post(f"/conversations/{convo}/messages", json={"content": f"m{i}"}, headers=auth(donor))

    latest = client.get(f"/conversations/{convo}/messages?limit=2", headers=auth(donor)).json()
    assert [m["content"] for m in latest] == ["m4", "m5"]
    older = client.get(f"/conversations/{convo}/messages?limit=3&before={latest[0]['id']}", headers=auth(donor)).json()
    assert [m["content"] for m in older] == ["m1", "m2", "m3"]

    # A cursor from someone else's thread is refused rather than silently ignored.
    other = user_token(client, "ravi@example.org")
    other_convo = _open(client, other, "Theirs", "x").json()["id"]
    other_msg = client.get(f"/conversations/{other_convo}/messages", headers=auth(other)).json()[0]["id"]
    assert client.get(f"/conversations/{convo}/messages?before={other_msg}", headers=auth(donor)).status_code == 404


def test_inbox_is_paged_across_both_stores(client):
    c = _conversation(client)
    client.post(f"/proposals/{c['proposal']}/messages", json={"content": "Proposal message"}, headers=auth(c["csr_token"]))
    ngo_org = c["ngo"]
    admin = c["admin_token"]
    for i in range(4):
        r = client.post("/conversations", json={"subject": f"Direct {i}", "message": "Hi", "org_id": ngo_org},
                        headers=auth(admin))
        assert r.status_code == 201, r.text

    everything = client.get("/inbox", headers=auth(c["ngo_token"])).json()
    assert len(everything) == 5
    pages = [client.get(f"/inbox?limit=2&offset={o}", headers=auth(c["ngo_token"])).json() for o in (0, 2, 4)]
    assert [len(p) for p in pages] == [2, 2, 1]
    assert [t["thread_id"] for p in pages for t in p] == [t["thread_id"] for t in everything]
    assert client.get("/inbox?limit=1000", headers=auth(c["ngo_token"])).status_code == 422


def test_inbox_preview_and_counts_come_from_sql_not_from_loaded_rows(client):
    donor = user_token(client, "asha@example.org")
    admin = _staff(client)
    convo = _open(client, donor, "Long", "x" * 4000).json()["id"]
    client.post(f"/conversations/{convo}/messages", json={"content": "Short reply"}, headers=auth(admin))
    client.post(f"/conversations/{convo}/messages", json={"content": "y" * 500}, headers=auth(admin))

    thread = client.get("/inbox", headers=auth(donor)).json()[0]
    assert thread["total_messages"] == 3
    assert thread["unread_count"] == 2
    assert thread["last_sender_side"] == "ADMIN"
    assert thread["last_message_preview"] == "y" * 160 + "…"

    # For staff, only the donor's opening message is inbound.
    unread = client.get("/inbox?unread_only=true", headers=auth(admin)).json()
    assert [(t["thread_id"], t["unread_count"]) for t in unread] == [(convo, 1)]
    client.post(f"/conversations/{convo}/read", headers=auth(admin))
    assert client.get("/inbox?unread_only=true", headers=auth(admin)).json() == []
    # The donor's own view is untouched by staff reading.
    assert client.get("/inbox?unread_only=true", headers=auth(donor)).json()[0]["unread_count"] == 2


def test_unread_only_uses_the_same_side_rule_as_the_per_row_check(client):
    """The unread filter runs in SQL before paging, so it carries its own copy of the
    side rule (inbox._my_side_sql). Assert it agrees with AccessScope.side_of."""
    from app.domain.conversations import scope_for
    from app.routers.inbox import _my_side_sql

    owner = user_token(client, "owner@ngo.org")
    ngo = _org(client, owner, "Shanti Trust")
    csr_token = user_token(client, "lead@foundation.org")
    csr = _org(client, csr_token, "Acme Foundation", "CSR")
    donor = user_token(client, "asha@example.org")
    admin = _staff(client)
    own = _org(client, admin, "Staff's Own Trust")

    _open(client, admin, "Staff to NGO", org_id=ngo)
    _open(client, owner, "NGO to staff", as_org_id=ngo)
    _open(client, donor, "Donor to staff")
    _open(client, donor, "Donor to NGO", target_org_id=ngo)
    _open(client, csr_token, "CSR to NGO", target_org_id=ngo, as_org_id=csr)
    _open(client, admin, "Staff's own org", as_org_id=own)

    with SessionLocal() as db:
        every = db.scalars(select(Conversation)).all()
        assert len(every) == 6
        for email in ("owner@ngo.org", "lead@foundation.org", "asha@example.org", "ops@platform.org"):
            user = db.scalar(select(User).where(User.email == email))
            scope = scope_for(db, user)
            by_sql = dict(db.execute(select(Conversation.id, _my_side_sql(scope)).where(scope.filter())).all())
            by_rule = {c.id: scope.side_of(c) for c in every if scope.side_of(c) is not None}
            assert by_sql == by_rule, f"for {email}: SQL {by_sql} vs rule {by_rule}"


# ------------------------------------------------------------------ F26: the pre-screen gate


def test_a_funder_does_not_see_a_proposal_awaiting_the_pre_screen(client):
    c = _conversation(client, prescreen=None)
    client.post(f"/proposals/{c['proposal']}/messages", json={"content": "From the NGO"}, headers=auth(c["ngo_token"]))

    assert client.get("/inbox", headers=auth(c["csr_token"])).json() == []
    assert client.post(f"/inbox/threads/{c['proposal']}/read", headers=auth(c["csr_token"])).status_code == 404
    # The NGO still sees its own proposal.
    ngo_view = client.get("/inbox", headers=auth(c["ngo_token"])).json()
    assert [t["thread_id"] for t in ngo_view] == [c["proposal"]]


def test_a_funder_does_not_see_a_proposal_the_pre_screen_rejected(client):
    c = _conversation(client, prescreen="ADMIN_REJECTED")

    assert client.get("/inbox", headers=auth(c["csr_token"])).json() == []
    assert client.get("/inbox?unread_only=true", headers=auth(c["csr_token"])).json() == []
    assert len(client.get("/inbox", headers=auth(c["ngo_token"])).json()) == 1


def test_a_funder_sees_a_proposal_once_the_pre_screen_clears_it(client):
    c = _conversation(client)
    csr_view = client.get("/inbox", headers=auth(c["csr_token"])).json()
    assert [t["thread_id"] for t in csr_view] == [c["proposal"]]
    assert csr_view[0]["status"] == "PENDING_CSR"
