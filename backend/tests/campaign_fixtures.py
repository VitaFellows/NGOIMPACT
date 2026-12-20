"""Public NGOs and campaigns set up directly in the database, for the public-campaign and
donation-amount tests. Direct setup keeps those tests independent of the verification and
campaign-review routes, which they do not exercise."""

from datetime import date

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Campaign, CampaignMilestone, DonationType, NgoProfile, Organization, ProfileStatus, VerificationStatus
from tests.helpers import auth, user_token


def ngo(client, *, public=True, email="owner@ngo.org") -> tuple[str, str]:
    """(owner token, org id) of an NGO that is public (verified, profile published) or not."""
    token = user_token(client, email)
    org_id = client.post("/orgs", json={"name": "Shanti Trust", "org_type": "NGO"}, headers=auth(token)).json()["id"]
    with SessionLocal() as db:
        db.get(Organization, org_id).verification_status = (
            VerificationStatus.APPROVED if public else VerificationStatus.PENDING
        )
        profile = db.scalar(select(NgoProfile).where(NgoProfile.org_id == org_id))
        if profile is None:
            profile = NgoProfile(org_id=org_id)
            db.add(profile)
        profile.status = ProfileStatus.PUBLISHED if public else ProfileStatus.DRAFT
        db.commit()
    return token, org_id


def campaign(org_id: str, status: str = "LIVE", **fields) -> str:
    """A campaign in the given status, with one CASH donation type and one milestone."""
    with SessionLocal() as db:
        row = Campaign(
            ngo_id=org_id, title=f"{status} campaign", description="Wells.", mission="Safe water.",
            beneficiary_description="300 households", impact_statement="Fewer illnesses.",
            budget_total=500_000, duration_months=6, status=status, **fields,
        )
        db.add(row)
        db.flush()
        db.add(DonationType(campaign_id=row.id, type="CASH", label="Cash", description="Cash", value_in_rupees=100))
        db.add(CampaignMilestone(
            campaign_id=row.id, sequence_num=1, title="Drill", description="Drill wells",
            target_date=date(2027, 1, 1), target_amount=100_000,
        ))
        db.commit()
        return row.id
