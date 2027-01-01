"""Share acquisition outcomes across research runs."""

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"


def upgrade():
    op.create_table(
        "acquisition_hosts",
        sa.Column("host", sa.Text(), primary_key=True),
        *(
            sa.Column(name, sa.Integer(), nullable=False)
            for name in ("ready", "denied", "empty", "rate_limited", "failed", "streak")
        ),
        sa.Column("last_attempt", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_ready", sa.DateTime(timezone=True)),
        sa.Column("retry_after", sa.DateTime(timezone=True)),
    )


def downgrade():
    op.drop_table("acquisition_hosts")
