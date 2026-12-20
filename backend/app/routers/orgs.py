from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.db import get_db
from app.deps import get_current_user, require_membership
from app.domain.visibility import PUBLIC_NGO_FILTER
from app.models import Membership, NgoProfile, Organization, Role, User
from app.ratelimit import enforce
from app.schemas import MemberAddAcceptedOut, MemberAddIn, MemberOut, OrgCreateIn, OrgOut, PublicOrgOut

router = APIRouter(prefix="/orgs", tags=["organizations"])

MANAGE_MEMBERS = frozenset({Role.OWNER, Role.ADMIN})

# Organizations one user may create per day. Each starts PENDING in the admin verification queue.
ORG_CREATE_LIMIT, ORG_CREATE_WINDOW = 5, 24 * 60 * 60

# The one reply to POST /orgs/{id}/members, whatever happened. Saying "no such account" or "already
# a member", or returning the account's name, would let any org owner probe who is registered.
MEMBER_ADD_ACCEPTED = (
    "If that email belongs to a registered account that is not already a member, "
    "it has been added with the requested role."
)


def _org_out(org: Organization) -> OrgOut:
    return OrgOut(
        id=org.id,
        name=org.name,
        org_type=org.org_type,
        verification_status=org.verification_status,
        verification_reason=org.verification_reason,
        verified_at=org.verified_at,
    )


@router.post("", response_model=OrgOut, status_code=status.HTTP_201_CREATED)
def create_org(
    payload: OrgCreateIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OrgOut:
    enforce("org_create", user.id, ORG_CREATE_LIMIT, ORG_CREATE_WINDOW)
    org = Organization(name=payload.name.strip(), org_type=payload.org_type)
    db.add(org)
    db.flush()
    db.add(Membership(org_id=org.id, user_id=user.id, role=Role.OWNER))
    record_audit(
        db,
        action="org.created",
        resource_type="organization",
        resource_id=org.id,
        actor_user_id=user.id,
        org_id=org.id,
        details={"org_type": payload.org_type.value},
    )
    db.commit()
    return _org_out(org)


@router.get("", response_model=list[OrgOut])
def list_my_orgs(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[OrgOut]:
    # Only organizations the caller belongs to. Never a global list.
    orgs = db.scalars(
        select(Organization)
        .join(Membership, Membership.org_id == Organization.id)
        .where(Membership.user_id == user.id)
        .order_by(Organization.name)
    ).all()
    return [_org_out(o) for o in orgs]


@router.get("/public/ngos", response_model=list[PublicOrgOut])
def list_all_ngos(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[PublicOrgOut]:
    """Verified NGOs with a published profile: the same set the public directory shows.

    The public projection only, never verification_reason or other reviewer notes.
    """
    ngos = db.scalars(
        select(Organization)
        .join(NgoProfile, NgoProfile.org_id == Organization.id)
        .where(*PUBLIC_NGO_FILTER)
        .order_by(Organization.name)
    ).all()
    return [
        PublicOrgOut(
            id=o.id,
            name=o.name,
            org_type=o.org_type,
            verification_status=o.verification_status,
            verified_at=o.verified_at,
        )
        for o in ngos
    ]


@router.get("/{org_id}", response_model=OrgOut)
def get_org(org_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> OrgOut:
    require_membership(db, user, org_id)
    org = db.get(Organization, org_id)
    if org is None:  # Membership row exists, so this is a data-integrity fault; fail loudly.
        raise RuntimeError(f"Membership references missing organization {org_id}")
    return _org_out(org)


@router.get("/{org_id}/members", response_model=list[MemberOut])
def list_members(org_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[MemberOut]:
    require_membership(db, user, org_id)
    rows = db.execute(
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.org_id == org_id)
        .order_by(User.email)
    ).all()
    return [MemberOut(user_id=u.id, email=u.email, full_name=u.full_name, role=m.role) for m, u in rows]


@router.post("/{org_id}/members", response_model=MemberAddAcceptedOut, status_code=status.HTTP_202_ACCEPTED)
def add_member(
    org_id: str,
    payload: MemberAddIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemberAddAcceptedOut:
    """Add a registered account to the org. OWNER or ADMIN only; only an OWNER can grant OWNER.

    The reply is the same whether the account exists, is added, or is already a member. Known
    gap: the account is added without its consent (invitations with acceptance are not built),
    and once added it shows in the member list. The added user can leave via DELETE
    /orgs/{org_id}/members/me.
    """
    actor = require_membership(db, user, org_id, allowed_roles=MANAGE_MEMBERS)
    # Decided from the caller's role alone, before looking the email up, so it reveals nothing.
    if payload.role == Role.OWNER and actor.role != Role.OWNER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an owner can grant the owner role")
    accepted = MemberAddAcceptedOut(message=MEMBER_ADD_ACCEPTED)
    invitee = db.scalar(select(User).where(User.email == payload.email.lower()))
    if invitee is None:
        return accepted
    existing = db.scalar(select(Membership).where(Membership.org_id == org_id, Membership.user_id == invitee.id))
    if existing is not None:
        return accepted
    membership = Membership(org_id=org_id, user_id=invitee.id, role=payload.role)
    db.add(membership)
    db.flush()
    record_audit(
        db,
        action="org.member_added",
        resource_type="membership",
        resource_id=membership.id,
        actor_user_id=user.id,
        org_id=org_id,
        details={"invitee_user_id": invitee.id, "role": payload.role.value},
    )
    db.commit()
    return accepted


@router.delete("/{org_id}/members/me", status_code=status.HTTP_204_NO_CONTENT)
def leave_org(org_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> None:
    """Remove the caller's own membership. The org's last OWNER cannot leave."""
    membership = require_membership(db, user, org_id)
    # Leaves are serialized per org on its row (NO KEY UPDATE, so inserts that reference the org
    # are not blocked). Two owners leaving at once then cannot each count the other as the
    # remaining owner, and a repeated request finds the membership already gone.
    db.execute(select(Organization.id).where(Organization.id == org_id).with_for_update(key_share=True))
    role = db.scalar(select(Membership.role).where(Membership.id == membership.id))
    if role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Organization not found")
    if role == Role.OWNER:
        owners = db.scalar(
            select(func.count())
            .select_from(Membership)
            .where(Membership.org_id == org_id, Membership.role == Role.OWNER)
        )
        if owners <= 1:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "You are the only owner of this organization. Add another owner before leaving.",
            )
    record_audit(
        db,
        action="org.member_left",
        resource_type="membership",
        resource_id=membership.id,
        actor_user_id=user.id,
        org_id=org_id,
        details={"role": role.value},
    )
    db.delete(membership)
    db.commit()
