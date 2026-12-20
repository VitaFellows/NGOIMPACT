"""Money limits shared by every donation and payment input. Amounts are integer minor units (paise)."""

# The largest single donation or payment any form accepts: ₹10,00,000 (ten lakh) in paise.
# A sanity ceiling against typos and abuse, not a business limit. It is the one definition used
# by every request schema that takes a donation or payment amount and by the org-level donation
# check, so the limits cannot drift apart. Running totals (campaigns.amount_raised,
# recurring_donations.total_amount_paid) are BIGINT, so no number of payments can overflow them.
MAX_DONATION_MINOR = 100_000_000
