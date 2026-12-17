from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from evalkit.db.models import Agent, AuthToken, TracingToken, User, Workspace
from evalkit.db.session import ALL_TENANTS, tenant_session


async def find_token(
    session_factory: async_sessionmaker[AsyncSession], token_hash: str
) -> tuple[AuthToken, str] | None:
    async with tenant_session(session_factory, ALL_TENANTS) as session:
        found = (
            await session.execute(
                select(AuthToken, func.coalesce(Workspace.tenant_id, User.tenant_id))
                .join(User, User.id == AuthToken.user_id)
                .outerjoin(Agent, Agent.id == AuthToken.agent_id)
                .outerjoin(Workspace, Workspace.id == Agent.workspace_id)
                .where(AuthToken.token_hash == token_hash, AuthToken.revoked_at.is_(None))
            )
        ).one_or_none()
    if found is None:
        return None
    return found[0], str(found[1])


async def use_tracing_token(
    session_factory: async_sessionmaker[AsyncSession], token_hash: str
) -> tuple[int, str] | None:
    async with tenant_session(session_factory, ALL_TENANTS) as session:
        found = (
            await session.execute(
                select(TracingToken.id, TracingToken.workspace_id, Workspace.tenant_id)
                .join(Workspace, Workspace.id == TracingToken.workspace_id)
                .where(TracingToken.token_hash == token_hash, TracingToken.revoked_at.is_(None))
            )
        ).one_or_none()
        if found is None:
            return None
        await session.execute(
            update(TracingToken)
            .where(TracingToken.id == found.id)
            .values(last_used_at=datetime.now(UTC))
        )
        await session.commit()
    return found.workspace_id, str(found.tenant_id)
