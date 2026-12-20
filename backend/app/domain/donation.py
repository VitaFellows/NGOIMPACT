"""Deterministic donation-target validation. No AI output reaches this code path."""

from app.domain.money import MAX_DONATION_MINOR
from app.models import Organization, OrgType, Project, ProjectStatus, ProfileStatus, VerificationStatus


class DonationError(ValueError):
    """Raised when a donation target is not valid. The message is shown to the donor."""


class DonationTargetUnavailable(DonationError):
    """The organization cannot receive donations.

    Raised with one message whatever the reason (no such org, not an NGO, not verified, profile
    not published), so an unauthenticated caller learns nothing about an org's state. This
    matches the single 404 of the public NGO profile.
    """


ORG_UNAVAILABLE_MESSAGE = "This NGO is not available for donations"


def validate_target(
    org: Organization | None,
    profile_status: ProfileStatus | None,
    project: Project | None,
    amount_minor: int,
) -> None:
    if (
        org is None
        or org.org_type is not OrgType.NGO
        or org.verification_status is not VerificationStatus.APPROVED
        or profile_status is not ProfileStatus.PUBLISHED
    ):
        raise DonationTargetUnavailable(ORG_UNAVAILABLE_MESSAGE)
    if project is not None:
        if project.org_id != org.id:
            raise DonationError("This project does not belong to the selected NGO")
        if project.status is not ProjectStatus.PUBLISHED:
            raise DonationError("This project is not currently open for donations")
    if amount_minor <= 0:
        raise DonationError("The donation amount must be greater than zero")
    if amount_minor > MAX_DONATION_MINOR:
        raise DonationError("The donation amount is larger than this form accepts")
