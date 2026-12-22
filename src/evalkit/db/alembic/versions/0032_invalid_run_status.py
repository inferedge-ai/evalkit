"""invalid run status

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-19

"""

from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

WITH_INVALID = (
    "status IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'timeout', 'invalid')"
)
WITHOUT_INVALID = "status IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'timeout')"


def upgrade() -> None:
    op.drop_constraint("ck_agent_runs_status", "agent_runs", type_="check")
    op.create_check_constraint("ck_agent_runs_status", "agent_runs", WITH_INVALID)


def downgrade() -> None:
    op.execute("UPDATE agent_runs SET status = 'failed' WHERE status = 'invalid'")
    op.drop_constraint("ck_agent_runs_status", "agent_runs", type_="check")
    op.create_check_constraint("ck_agent_runs_status", "agent_runs", WITHOUT_INVALID)
