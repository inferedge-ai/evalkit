from __future__ import annotations

import hashlib
import re
import secrets
from datetime import UTC, datetime
from typing import cast

from pydantic import BaseModel
from sqlalchemy import CursorResult, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from evalkit.contracts.enums import TokenKind
from evalkit.core.workspace import Reference, slug
from evalkit.db import models
from evalkit.db.session import tenant_session


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


TRACING_TOKEN_MARKER = "ekt"
SECRET_CHARS_SHOWN = 8
UNSAFE_LABEL_CHARS = re.compile(r"[^A-Za-z0-9._-]")


class DuplicateTokenName(Exception):
    pass


class TracingTokenRecord(BaseModel):
    id: int
    workspace: str
    name: str
    description: str | None
    prefix: str
    created_by: str
    created_at: datetime
    last_used_at: datetime | None


class AgentTokenRecord(BaseModel):
    id: int
    agent: str
    created_by: str
    created_at: datetime
    last_used_at: datetime | None


class AgentTokens:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], tenant_id: str):
        self._sessions = session_factory
        self._tenant_id = tenant_id

    def _session(self):
        return tenant_session(self._sessions, self._tenant_id)

    async def create(self, *, agent_id: int, user_id: int) -> tuple[str, AgentTokenRecord]:
        token = secrets.token_urlsafe(32)
        async with self._session() as session:
            row = models.AuthToken(
                user_id=user_id,
                token_hash=token_hash(token),
                expires_at=None,
                kind=TokenKind.AGENT,
                agent_id=agent_id,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            records = await self._records(session, [row])
        return token, records[0]

    async def _records(
        self, session: AsyncSession, rows: list[models.AuthToken]
    ) -> list[AgentTokenRecord]:
        out: list[AgentTokenRecord] = []
        for row in rows:
            name, workspace = (
                await session.execute(
                    select(models.Agent.name, models.Workspace.name)
                    .join(models.Workspace, models.Workspace.id == models.Agent.workspace_id)
                    .where(models.Agent.id == row.agent_id)
                )
            ).one()
            user = (
                await session.execute(select(models.User).where(models.User.id == row.user_id))
            ).scalar_one()
            out.append(
                AgentTokenRecord(
                    id=row.id,
                    agent=slug(Reference(name, workspace)),
                    created_by=user.username,
                    created_at=row.created_at,
                    last_used_at=row.last_used_at,
                )
            )
        return out

    async def list(self, *, user_id: int | None) -> list[AgentTokenRecord]:
        where = [
            models.AuthToken.kind == TokenKind.AGENT,
            models.AuthToken.revoked_at.is_(None),
            models.User.tenant_id == self._tenant_id,
        ]
        if user_id is not None:
            where.append(models.AuthToken.user_id == user_id)
        async with self._session() as session:
            rows = (
                (
                    await session.execute(
                        select(models.AuthToken)
                        .join(models.User, models.User.id == models.AuthToken.user_id)
                        .where(*where)
                        .order_by(models.AuthToken.id)
                    )
                )
                .scalars()
                .all()
            )
            return await self._records(session, list(rows))

    async def revoke(self, token_id: int, *, user_id: int | None, revoked_by: int) -> bool:
        where = [
            models.AuthToken.id == token_id,
            models.AuthToken.kind == TokenKind.AGENT,
            models.AuthToken.revoked_at.is_(None),
            models.AuthToken.user_id.in_(
                select(models.User.id).where(models.User.tenant_id == self._tenant_id)
            ),
        ]
        if user_id is not None:
            where.append(models.AuthToken.user_id == user_id)
        async with self._session() as session:
            result = cast(
                CursorResult,
                await session.execute(
                    update(models.AuthToken)
                    .where(*where)
                    .values(revoked_at=datetime.now(UTC), revoked_by=revoked_by)
                ),
            )
            await session.commit()
        return bool(result.rowcount)


class TracingTokens:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], tenant_id: str):
        self._sessions = session_factory
        self._tenant_id = tenant_id

    def _session(self):
        return tenant_session(self._sessions, self._tenant_id)

    def _select_live(self):
        return (
            select(models.TracingToken, models.Workspace.name, models.User.username)
            .join(models.Workspace, models.Workspace.id == models.TracingToken.workspace_id)
            .join(models.User, models.User.id == models.TracingToken.created_by)
            .where(models.TracingToken.revoked_at.is_(None))
        )

    async def create(
        self,
        *,
        workspace_id: int,
        workspace: str,
        name: str,
        description: str | None,
        user_id: int,
    ) -> tuple[str, TracingTokenRecord]:
        label = UNSAFE_LABEL_CHARS.sub("-", workspace)
        head = f"{TRACING_TOKEN_MARKER}_{self._tenant_id}_{label}_"
        token = head + secrets.token_urlsafe(32)
        async with self._session() as session:
            token_id = await session.scalar(
                insert(models.TracingToken)
                .values(
                    workspace_id=workspace_id,
                    name=name,
                    description=description,
                    prefix=token[: len(head) + SECRET_CHARS_SHOWN],
                    token_hash=token_hash(token),
                    created_by=user_id,
                )
                .on_conflict_do_nothing(
                    index_elements=["workspace_id", "name"],
                    index_where=models.TracingToken.revoked_at.is_(None),
                )
                .returning(models.TracingToken.id)
            )
            if token_id is None:
                raise DuplicateTokenName(name)
            await session.commit()
            found = (
                await session.execute(self._select_live().where(models.TracingToken.id == token_id))
            ).one()
        return token, _build_tracing_record(*found)

    async def list(self, *, workspace_id: int) -> list[TracingTokenRecord]:
        async with self._session() as session:
            rows = (
                await session.execute(
                    self._select_live()
                    .where(models.TracingToken.workspace_id == workspace_id)
                    .order_by(models.TracingToken.id)
                )
            ).all()
        return [_build_tracing_record(*row) for row in rows]

    async def revoke(self, token_id: int, *, workspace_id: int, revoked_by: int) -> bool:
        async with self._session() as session:
            result = cast(
                CursorResult,
                await session.execute(
                    update(models.TracingToken)
                    .where(
                        models.TracingToken.id == token_id,
                        models.TracingToken.workspace_id == workspace_id,
                        models.TracingToken.revoked_at.is_(None),
                    )
                    .values(revoked_at=datetime.now(UTC), revoked_by=revoked_by)
                ),
            )
            await session.commit()
        return bool(result.rowcount)


def _build_tracing_record(
    row: models.TracingToken, workspace: str, username: str
) -> TracingTokenRecord:
    return TracingTokenRecord(
        id=row.id,
        workspace=workspace,
        name=row.name,
        description=row.description,
        prefix=row.prefix,
        created_by=username,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
    )
