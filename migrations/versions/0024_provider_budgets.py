"""Durable shared pre-call provider reservations, separate from job budgets."""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "provider_budget_windows",
        sa.Column("provider", sa.String(16), primary_key=True),
        sa.Column("period", sa.String(8), primary_key=True),
        sa.Column("starts_on", sa.Date(), primary_key=True),
        sa.Column("reserved", sa.Integer(), nullable=False),
        sa.CheckConstraint("provider IN ('serper','sarvam')", name="ck_provider_budget_provider"),
        sa.CheckConstraint("period IN ('day','month')", name="ck_provider_budget_period"),
        sa.CheckConstraint("reserved >= 0", name="ck_provider_budget_reserved"),
    )


def downgrade():
    op.drop_table("provider_budget_windows")
