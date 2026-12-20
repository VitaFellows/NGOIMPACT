"""One place to see every conversation you are part of.

Two stores feed this: proposal_messages (an NGO and a funder, keyed by a proposal) and
conversation_messages (direct threads with platform staff, keyed by participants).
They stay separate because they are keyed differently; this module is the single place
that presents them as one list, so a user never has to know which is which.

Every read here is bounded and batched:
  - Threads are chosen in SQL, newest activity first, one page at a time. A platform
    admin can see every donor-staff thread on the platform, so "load them all" is not an
    option.
  - Message bodies are never loaded. Counts, unread counts and the last message are
    computed in SQL for the threads on the page only, and the preview is cut in SQL.
  - The number of queries is fixed regardless of how many threads a user has.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import ColumnElement, and_, case, exists, false, func, literal, or_, select, update
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user
from app.domain.conversations import ADMIN, DONOR, ORG, AccessScope, scope_for
from app.models import (
    Conversation,
    ConversationKind,
    ConversationMessage,
    Membership,
    Opportunity,
    Organization,
    OrgType,
    Proposal,
    ProposalMessage,
    User,
)
from app.schemas import InboxThreadOut

router = APIRouter(prefix="/inbox", tags=["inbox"])

_PREVIEW_CHARS = 160
_STAFF_LABEL = "Platform staff"

INBOX_DEFAULT_LIMIT = 50
INBOX_MAX_LIMIT = 200
# Offset paging merges two stores, so each page reads up to offset + limit rows from each.
INBOX_MAX_OFFSET = 5000

# The proposal statuses a funder may see. The platform pre-screens every proposal before
# the CSR sees it (POST /admin/proposals/{id}/decisions): SUBMITTED is still waiting for
# that, and ADMIN_REJECTED never cleared it. An allow-list, so a status added later stays
# hidden from the CSR until someone decides otherwise.
CSR_VISIBLE_PROPOSAL_STATUSES = ("PENDING_CSR", "CHANGES_REQUESTED", "APPROVED")


def _preview(content: str) -> str:
    return content[:_PREVIEW_CHARS] + ("…" if len(content) > _PREVIEW_CHARS else "")


def _names_by_id(db: Session, org_ids: set[str]) -> dict[str, str]:
    """Organisation names for a set of ids, in one query."""
    if not org_ids:
        return {}
    rows = db.execute(
        select(Organization.id, Organization.name).where(Organization.id.in_(org_ids))
    ).all()
    return {org_id: name for org_id, name in rows}


def _sort_key(last_at: datetime | None, created_at: datetime, thread_id: str) -> tuple:
    """Newest activity first; threads nobody has spoken in sort last, newest first among
    themselves. Matches the ORDER BY used in SQL, so merging two stores page by page is exact."""
    return (last_at is not None, last_at or created_at, created_at, thread_id)


# ------------------------------------------------------------------ proposal threads


def _member_org_ids(db: Session, user: User) -> tuple[list[str], list[str]]:
    rows = db.execute(
        select(Organization.id, Organization.org_type)
        .join(Membership, Membership.org_id == Organization.id)
        .where(Membership.user_id == user.id)
    ).all()
    ngo_ids = [oid for oid, otype in rows if otype is OrgType.NGO]
    csr_ids = [oid for oid, otype in rows if otype is OrgType.CSR]
    return ngo_ids, csr_ids


def _proposal_visibility(ngo_ids: list[str], csr_ids: list[str]) -> tuple[ColumnElement[bool], ColumnElement[str]]:
    """(which proposal rows this user may see, which side they sit on) as SQL.

    The NGO side sees its own proposals in every state. The funder side sees proposals
    on its opportunities only once the platform pre-screen has cleared them. A user on
    both sides is shown as the NGO side; the distinction only drives labelling.
    """
    clauses: list[ColumnElement[bool]] = []
    if ngo_ids:
        clauses.append(Proposal.ngo_id.in_(ngo_ids))
    if csr_ids:
        clauses.append(
            and_(
                Proposal.opportunity_id.in_(select(Opportunity.id).where(Opportunity.org_id.in_(csr_ids))),
                Proposal.status.in_(CSR_VISIBLE_PROPOSAL_STATUSES),
            )
        )
    visible = or_(*clauses) if clauses else false()
    side = case((Proposal.ngo_id.in_(ngo_ids), literal("NGO")), else_=literal("CSR")) if ngo_ids else literal("CSR")
    return visible, side


def _proposal_side(db: Session, user: User, proposal_id: str) -> str | None:
    """The side this user sits on for one proposal thread, or None if they may not see it."""
    ngo_ids, csr_ids = _member_org_ids(db, user)
    visible, side = _proposal_visibility(ngo_ids, csr_ids)
    return db.scalar(select(side).select_from(Proposal).where(Proposal.id == proposal_id, visible))


def _proposal_threads(db: Session, user: User, window: int, unread_only: bool) -> list[tuple[tuple, InboxThreadOut]]:
    ngo_ids, csr_ids = _member_org_ids(db, user)
    if not ngo_ids and not csr_ids:
        return []
    visible, side = _proposal_visibility(ngo_ids, csr_ids)

    last_at = (
        select(func.max(ProposalMessage.created_at))
        .where(ProposalMessage.proposal_id == Proposal.id)
        .correlate(Proposal)
        .scalar_subquery()
    )
    query = select(Proposal, side.label("my_side"), last_at.label("last_at")).where(visible)
    if unread_only:
        query = query.where(
            exists().where(
                ProposalMessage.proposal_id == Proposal.id,
                ProposalMessage.read_at.is_(None),
                ProposalMessage.sender_type != side,
            )
        )
    rows = db.execute(
        query.order_by(last_at.desc().nulls_last(), Proposal.created_at.desc(), Proposal.id.desc()).limit(window)
    ).all()
    if not rows:
        return []

    proposal_ids = [p.id for p, _, _ in rows]
    opportunities = {
        o.id: o
        for o in db.scalars(select(Opportunity).where(Opportunity.id.in_({p.opportunity_id for p, _, _ in rows}))).all()
    }
    # Counterparties: the funder's organisation for an NGO, the NGO for a funder.
    org_names = _names_by_id(db, {p.ngo_id for p, _, _ in rows} | {o.org_id for o in opportunities.values()})

    counts: dict[str, dict[str, tuple[int, int]]] = {}
    for pid, sender, total, unread in db.execute(
        select(
            ProposalMessage.proposal_id,
            ProposalMessage.sender_type,
            func.count(),
            func.count().filter(ProposalMessage.read_at.is_(None)),
        )
        .where(ProposalMessage.proposal_id.in_(proposal_ids))
        .group_by(ProposalMessage.proposal_id, ProposalMessage.sender_type)
    ).all():
        counts.setdefault(pid, {})[sender] = (total, unread)

    last_messages = {
        pid: (snippet, created, sender)
        for pid, snippet, created, sender in db.execute(
            select(
                ProposalMessage.proposal_id,
                func.substr(ProposalMessage.content, 1, _PREVIEW_CHARS + 1),
                ProposalMessage.created_at,
                ProposalMessage.sender_type,
            )
            .where(ProposalMessage.proposal_id.in_(proposal_ids))
            .distinct(ProposalMessage.proposal_id)
            .order_by(ProposalMessage.proposal_id, ProposalMessage.created_at.desc(), ProposalMessage.id.desc())
        ).all()
    }

    threads: list[tuple[tuple, InboxThreadOut]] = []
    for proposal, my_side, last_activity in rows:
        opportunity = opportunities.get(proposal.opportunity_id)
        other_id = (opportunity.org_id if opportunity else None) if my_side == "NGO" else proposal.ngo_id
        per_sender = counts.get(proposal.id, {})
        last = last_messages.get(proposal.id)
        thread = InboxThreadOut(
            thread_id=proposal.id,
            kind="PROPOSAL",
            title=opportunity.title if opportunity else "(removed opportunity)",
            counterparty_name=org_names.get(other_id, "(unknown organisation)"),
            my_side=my_side,
            status=proposal.status,
            total_messages=sum(total for total, _ in per_sender.values()),
            unread_count=sum(unread for sender, (_, unread) in per_sender.items() if sender != my_side),
            last_message_preview=_preview(last[0]) if last else None,
            last_message_at=last[1] if last else None,
            last_sender_side=last[2] if last else None,
            proposal_id=proposal.id,
            opportunity_id=proposal.opportunity_id,
        )
        threads.append((_sort_key(last_activity, proposal.created_at, proposal.id), thread))
    return threads


# ------------------------------------------------------------------ direct threads


def _my_side_sql(scope: AccessScope) -> ColumnElement[str]:
    """AccessScope.side_of as a SQL expression, for the unread filter, which has to run
    before paging. tests/test_messaging_limits.py asserts the two agree."""
    in_my_org = Conversation.org_id.in_(scope.org_ids) if scope.org_ids else false()
    is_me = Conversation.donor_user_id == scope.user_id
    return case(
        (Conversation.kind == ConversationKind.ADMIN_ORG, case((in_my_org, literal(ORG)), else_=literal(ADMIN))),
        (Conversation.kind == ConversationKind.DONOR_ADMIN, case((is_me, literal(DONOR)), else_=literal(ADMIN))),
        (Conversation.kind == ConversationKind.ORG_ORG, literal(ORG)),
        (Conversation.kind == ConversationKind.DONOR_NGO, case((is_me, literal(DONOR)), else_=literal(ORG))),
        else_=None,
    )


def _direct_threads(db: Session, user: User, window: int, unread_only: bool) -> list[tuple[tuple, InboxThreadOut]]:
    scope = scope_for(db, user)
    last_at = (
        select(func.max(ConversationMessage.created_at))
        .where(ConversationMessage.conversation_id == Conversation.id)
        .correlate(Conversation)
        .scalar_subquery()
    )
    query = select(Conversation, last_at.label("last_at")).where(scope.filter())
    if unread_only:
        query = query.where(
            exists().where(
                ConversationMessage.conversation_id == Conversation.id,
                ConversationMessage.read_at.is_(None),
                ConversationMessage.sender_side != _my_side_sql(scope),
            )
        )
    rows = db.execute(
        query.order_by(last_at.desc().nulls_last(), Conversation.created_at.desc(), Conversation.id.desc()).limit(window)
    ).all()

    sides = {c.id: scope.side_of(c) for c, _ in rows}
    # scope.filter() and scope.side_of come from the same AccessScope, so this should
    # never drop a row. Guarding anyway: a mismatch must hide a thread, never expose one.
    rows = [(c, last) for c, last in rows if sides[c.id] is not None]
    if not rows:
        return []
    conversations = [c for c, _ in rows]
    conversation_ids = [c.id for c in conversations]

    # Counterparty names, batched: organisations for staff viewing org threads, for
    # either side of an ORG_ORG thread, and for the NGO side of a DONOR_NGO thread; donor
    # display names for staff viewing donor threads and for the NGO side of DONOR_NGO.
    needed_org_ids = {
        c.org_id for c in conversations if c.org_id and sides[c.id] == ADMIN and c.kind is ConversationKind.ADMIN_ORG
    }
    for c in conversations:
        if c.kind is ConversationKind.ORG_ORG:
            # Whichever of the two is not mine is the counterparty.
            other = c.counterparty_org_id if c.org_id in scope.org_ids else c.org_id
            if other:
                needed_org_ids.add(other)
        elif c.kind is ConversationKind.DONOR_NGO and sides[c.id] == DONOR and c.org_id:
            needed_org_ids.add(c.org_id)
    org_names = _names_by_id(db, needed_org_ids)

    needed_donor_ids = {
        c.donor_user_id
        for c in conversations
        if c.donor_user_id
        and (
            (sides[c.id] == ADMIN and c.kind is ConversationKind.DONOR_ADMIN)
            or (sides[c.id] == ORG and c.kind is ConversationKind.DONOR_NGO)
        )
    }
    donor_names: dict[str, str] = {}
    if needed_donor_ids:
        donor_names = {
            uid: name
            for uid, name in db.execute(select(User.id, User.full_name).where(User.id.in_(needed_donor_ids))).all()
        }

    counts: dict[str, dict[str, tuple[int, int]]] = {}
    for cid, sender, total, unread in db.execute(
        select(
            ConversationMessage.conversation_id,
            ConversationMessage.sender_side,
            func.count(),
            func.count().filter(ConversationMessage.read_at.is_(None)),
        )
        .where(ConversationMessage.conversation_id.in_(conversation_ids))
        .group_by(ConversationMessage.conversation_id, ConversationMessage.sender_side)
    ).all():
        counts.setdefault(cid, {})[sender] = (total, unread)

    last_messages = {
        cid: (snippet, created, sender)
        for cid, snippet, created, sender in db.execute(
            select(
                ConversationMessage.conversation_id,
                func.substr(ConversationMessage.content, 1, _PREVIEW_CHARS + 1),
                ConversationMessage.created_at,
                ConversationMessage.sender_side,
            )
            .where(ConversationMessage.conversation_id.in_(conversation_ids))
            .distinct(ConversationMessage.conversation_id)
            .order_by(
                ConversationMessage.conversation_id,
                ConversationMessage.created_at.desc(),
                ConversationMessage.id.desc(),
            )
        ).all()
    }

    threads: list[tuple[tuple, InboxThreadOut]] = []
    for conversation, last_activity in rows:
        my_side = sides[conversation.id]
        if conversation.kind is ConversationKind.ORG_ORG:
            other_org_id = conversation.counterparty_org_id if conversation.org_id in scope.org_ids else conversation.org_id
            counterparty = org_names.get(other_org_id, "(unknown organisation)")
        elif conversation.kind is ConversationKind.DONOR_NGO:
            counterparty = (
                donor_names.get(conversation.donor_user_id, "(unknown donor)")
                if my_side == ORG
                else org_names.get(conversation.org_id, "(unknown organisation)")
            )
        elif my_side == ADMIN:
            if conversation.kind is ConversationKind.ADMIN_ORG:
                counterparty = org_names.get(conversation.org_id, "(unknown organisation)")
            else:
                counterparty = donor_names.get(conversation.donor_user_id, "(unknown donor)")
        else:
            # The organisation and donor sides are both talking to the platform.
            counterparty = _STAFF_LABEL

        per_sender = counts.get(conversation.id, {})
        last = last_messages.get(conversation.id)
        thread = InboxThreadOut(
            thread_id=conversation.id,
            kind=conversation.kind.value,
            title=conversation.subject,
            counterparty_name=counterparty,
            my_side=my_side,
            status=conversation.status,
            total_messages=sum(total for total, _ in per_sender.values()),
            unread_count=sum(unread for sender, (_, unread) in per_sender.items() if sender != my_side),
            last_message_preview=_preview(last[0]) if last else None,
            last_message_at=last[1] if last else None,
            last_sender_side=last[2] if last else None,
            conversation_id=conversation.id,
        )
        threads.append((_sort_key(last_activity, conversation.created_at, conversation.id), thread))
    return threads


@router.get("", response_model=list[InboxThreadOut])
def list_threads(
    unread_only: bool = False,
    limit: int = Query(default=INBOX_DEFAULT_LIMIT, ge=1, le=INBOX_MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=INBOX_MAX_OFFSET),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[InboxThreadOut]:
    """Conversations this user is part of, across all channels, newest activity first.

    One page at a time: `limit` threads starting at `offset`. A page shorter than `limit`
    is the last one.
    """
    window = offset + limit
    threads = _proposal_threads(db, user, window, unread_only) + _direct_threads(db, user, window, unread_only)
    threads.sort(key=lambda pair: pair[0], reverse=True)
    return [thread for _, thread in threads[offset : offset + limit]]


@router.post("/threads/{proposal_id}/read")
def mark_thread_read(
    proposal_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    """Mark the other side's messages in a proposal thread as read.

    Direct conversations have their own endpoint, POST /conversations/{id}/read, because
    they are a different store; this one stays specific to proposal threads.
    """
    my_side = _proposal_side(db, user, proposal_id)
    if my_side is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")

    result = db.execute(
        update(ProposalMessage)
        .where(
            ProposalMessage.proposal_id == proposal_id,
            ProposalMessage.sender_type != my_side,
            ProposalMessage.read_at.is_(None),
        )
        .values(read_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return {"marked_read": result.rowcount}
