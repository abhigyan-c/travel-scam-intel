"""Record public membership at run start. Legacy baselines remain unknown."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0025"
down_revision = "0024"
branch_labels = depends_on = None


def upgrade():
    op.add_column("research_runs", sa.Column("baseline_pattern_ids", JSONB, nullable=True))


def downgrade():
    op.drop_column("research_runs", "baseline_pattern_ids")
