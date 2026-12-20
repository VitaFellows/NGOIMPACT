"""Widen running money totals to BIGINT.

campaigns.amount_raised and recurring_donations.total_amount_paid are running totals in paise
that grow with every completed payment. As int4 they top out at 2,147,483,647 paise (about
₹2.1 crore). Once a total reached that value, every later payment for the campaign failed with
"integer out of range" and rolled back, so real donations could not complete. BIGINT removes
the ceiling. Single amounts stay int4: every request schema caps them at MAX_DONATION_MINOR
(app/domain/money.py), far below the int4 limit.

Revision ID: 0023_money_totals_bigint
Revises: 0022_receivables
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0023_money_totals_bigint"
down_revision: str | None = "0022_receivables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "campaigns", "amount_raised",
        type_=sa.BigInteger(), existing_type=sa.Integer(),
        existing_nullable=False, existing_server_default="0",
    )
    op.alter_column(
        "recurring_donations", "total_amount_paid",
        type_=sa.BigInteger(), existing_type=sa.Integer(),
        existing_nullable=False, existing_server_default="0",
    )


def downgrade() -> None:
    # Fails, deliberately, if any total has already grown past the int4 range.
    op.alter_column(
        "recurring_donations", "total_amount_paid",
        type_=sa.Integer(), existing_type=sa.BigInteger(),
        existing_nullable=False, existing_server_default="0",
    )
    op.alter_column(
        "campaigns", "amount_raised",
        type_=sa.Integer(), existing_type=sa.BigInteger(),
        existing_nullable=False, existing_server_default="0",
    )
