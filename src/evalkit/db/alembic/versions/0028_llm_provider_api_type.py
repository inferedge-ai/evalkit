"""llm provider api type

Revision ID: 0028
Revises: 0027
Create Date: 2026-11-30

"""

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "llm_providers",
        sa.Column("api_type", sa.String(32), nullable=False, server_default="openai"),
    )


def downgrade() -> None:
    op.drop_column("llm_providers", "api_type")
