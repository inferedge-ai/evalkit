"""case conversation

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-18

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("case_versions", sa.Column("conversation", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("case_versions", "conversation")
