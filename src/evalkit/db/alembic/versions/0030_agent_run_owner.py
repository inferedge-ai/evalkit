"""agent run owner and session start

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-24

"""

import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_runs", sa.Column("user_id", sa.String(255), nullable=True))
    op.add_column("agent_runs", sa.Column("org_id", sa.String(255), nullable=True))
    op.add_column(
        "agent_runs", sa.Column("session_started_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("agent_runs", "session_started_at")
    op.drop_column("agent_runs", "org_id")
    op.drop_column("agent_runs", "user_id")
