"""experiment run starts

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-03

"""

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "experiment_run_starts",
        sa.Column("experiment_id", sa.Integer(), nullable=False),
        sa.Column("case_ref", sa.Integer(), nullable=False),
        sa.Column("repetition", sa.Integer(), nullable=False),
        sa.Column("holder", sa.String(255), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["experiment_id", "case_ref"],
            ["experiment_cases.experiment_id", "experiment_cases.case_ref"],
        ),
        sa.PrimaryKeyConstraint("experiment_id", "case_ref", "repetition"),
    )


def downgrade() -> None:
    op.drop_table("experiment_run_starts")
