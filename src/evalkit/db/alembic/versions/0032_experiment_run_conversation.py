"""experiment run conversation and invalid reason

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-24

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("experiment_runs", sa.Column("invalid_reason", sa.Text(), nullable=True))
    op.add_column("experiment_runs", sa.Column("conversation", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("experiment_runs", "conversation")
    op.drop_column("experiment_runs", "invalid_reason")
