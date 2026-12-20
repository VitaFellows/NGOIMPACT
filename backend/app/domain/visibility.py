"""The public-visibility gate, shared by every public listing.

An NGO is visible publicly only once Imparency has verified it and it has chosen to publish
its profile. A campaign is visible publicly only when its NGO is, and its status is public.
One definition, reused everywhere, so no listing can drift from this rule.
"""

from app.models import NgoProfile, Organization, OrgType, ProfileStatus, VerificationStatus

PUBLIC_NGO_FILTER = (
    Organization.org_type == OrgType.NGO,
    Organization.verification_status == VerificationStatus.APPROVED,
    NgoProfile.status == ProfileStatus.PUBLISHED,
)

# Campaign statuses the public may see. A campaign moves DRAFT -> PENDING_REVIEW -> LIVE, or to
# REJECTED / CHANGES_REQUESTED; of these only LIVE is public. Add a status here (for example a
# future COMPLETED) to make it public on every public campaign route at once.
PUBLIC_CAMPAIGN_STATUSES: tuple[str, ...] = ("LIVE",)
