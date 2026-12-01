from datetime import UTC, datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from evalkit.contracts.enums import TraceImportStatus, TraceProvider
from evalkit.core.agents import UnknownAgent
from evalkit.core.traces.importer import (
    ACTIVE_IMPORT,
    IMPORT_LEASE_SECONDS,
    IMPORT_STOPPED_ERROR,
    ImportJob,
)
from evalkit.core.traces.sources import newest_first
from evalkit.db import models
from evalkit.db.locks import lock_name
from evalkit.db.session import ALL_TENANTS, tenant_session
from evalkit.db.trace_sources import UnknownTraceSource
from evalkit.store.base import Conflict

ACTIVE = [s.value for s in ACTIVE_IMPORT]
RESTARTABLE = [TraceImportStatus.FAILED.value, TraceImportStatus.STOPPED.value]


class UnknownTraceImport(KeyError):
    def __init__(self, import_id: int):
        super().__init__(f"unknown trace import: {import_id}")


class ImportRunning(Conflict):
    def __init__(self, import_id: int):
        super().__init__(f"import {import_id} is already running for this agent")


class ImportNotActive(Conflict):
    def __init__(self, import_id: int, status: str, action: str):
        super().__init__(f"import {import_id} is {status}; only {action}")


class TraceImportView(BaseModel):
    id: int
    agent: str
    source: str
    project: str
    since: datetime
    until: datetime
    resume_from: datetime
    trace_filter: str | None
    status: TraceImportStatus
    progress: float
    traces: int
    spans: int
    sample_session: str | None
    error: str | None
    created_by: str | None
    created_at: datetime
    finished_at: datetime | None


def _lease() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=IMPORT_LEASE_SECONDS)


def compute_progress(
    status: TraceImportStatus,
    provider: TraceProvider,
    since: datetime,
    until: datetime,
    resume_from: datetime,
) -> float:
    if status is TraceImportStatus.DONE:
        return 1.0
    covered = (until - resume_from) if newest_first(provider) else (resume_from - since)
    return min(1.0, max(0.0, covered / (until - since)))


def _view(
    row: models.TraceImport,
    agent: str,
    workspace: str,
    source: str,
    provider: str,
    user: str | None,
) -> TraceImportView:
    status = TraceImportStatus(row.status)
    return TraceImportView(
        id=row.id,
        agent=f"{agent}@{workspace}",
        source=source,
        project=row.project,
        since=row.since,
        until=row.until,
        resume_from=row.resume_from,
        trace_filter=row.trace_filter,
        status=status,
        progress=compute_progress(
            status, TraceProvider(provider), row.since, row.until, row.resume_from
        ),
        traces=row.traces,
        spans=row.spans,
        sample_session=row.sample_session,
        error=row.error,
        created_by=user,
        created_at=row.created_at,
        finished_at=row.finished_at,
    )


async def _refuse_second(session: AsyncSession, agent_id: int) -> None:
    await lock_name(session, "trace-import", str(agent_id))
    running = await session.scalar(
        select(models.TraceImport.id).where(
            models.TraceImport.agent_id == agent_id, models.TraceImport.status.in_(ACTIVE)
        )
    )
    if running is not None:
        raise ImportRunning(running)


class TraceImportStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], tenant_id: str):
        self._sessions = session_factory
        self._tenant_id = tenant_id

    def _session(self):
        return tenant_session(self._sessions, self._tenant_id)

    def _views(self):
        return (
            select(
                models.TraceImport,
                models.Agent.name,
                models.Workspace.name,
                models.TraceSource.name,
                models.TraceSource.provider,
                models.User.username,
            )
            .join(models.Agent, models.Agent.id == models.TraceImport.agent_id)
            .join(models.Workspace, models.Workspace.id == models.Agent.workspace_id)
            .join(models.TraceSource, models.TraceSource.id == models.TraceImport.trace_source_id)
            .outerjoin(models.User, models.User.id == models.TraceImport.created_by)
            .where(models.Workspace.tenant_id == self._tenant_id)
        )

    async def _check_same_tenant(
        self, session: AsyncSession, agent_id: int, trace_source_id: int
    ) -> None:
        agent_tenant = await session.scalar(
            select(models.Workspace.tenant_id)
            .join(models.Agent, models.Agent.workspace_id == models.Workspace.id)
            .where(models.Agent.id == agent_id)
        )
        if agent_tenant != self._tenant_id:
            raise UnknownAgent(str(agent_id))
        source_tenant = await session.scalar(
            select(models.TraceSource.tenant_id).where(models.TraceSource.id == trace_source_id)
        )
        if source_tenant != self._tenant_id:
            raise UnknownTraceSource(str(trace_source_id))

    async def _one(self, session: AsyncSession, agent_id: int, import_id: int) -> TraceImportView:
        found = (
            await session.execute(
                self._views().where(
                    models.TraceImport.id == import_id, models.TraceImport.agent_id == agent_id
                )
            )
        ).one_or_none()
        if found is None:
            raise UnknownTraceImport(import_id)
        return _view(*found)

    async def create(
        self,
        agent_id: int,
        trace_source_id: int,
        project: str,
        trace_filter: str | None,
        since: datetime,
        until: datetime,
        created_by: int | None,
        holder: str,
    ) -> TraceImportView:
        async with self._session() as session:
            await self._check_same_tenant(session, agent_id, trace_source_id)
            await _refuse_second(session, agent_id)
            provider = TraceProvider(
                await session.scalar(
                    select(models.TraceSource.provider).where(
                        models.TraceSource.id == trace_source_id
                    )
                )
            )
            row = models.TraceImport(
                agent_id=agent_id,
                trace_source_id=trace_source_id,
                project=project,
                since=since,
                until=until,
                resume_from=until if newest_first(provider) else since,
                resume_trace_ids=[],
                trace_filter=trace_filter,
                status=TraceImportStatus.RUNNING.value,
                traces=0,
                spans=0,
                lease_holder=holder,
                lease_expires_at=_lease(),
                created_by=created_by,
            )
            session.add(row)
            await session.commit()
            return await self._one(session, agent_id, row.id)

    async def scheduled_until(self, agent_id: int) -> datetime | None:
        async with self._session() as session:
            return await session.scalar(
                select(func.max(models.TraceImport.until)).where(
                    models.TraceImport.agent_id == agent_id,
                    models.TraceImport.created_by.is_(None),
                    models.TraceImport.status == TraceImportStatus.DONE.value,
                )
            )

    async def cut_off_scheduled(self, agent_id: int) -> TraceImportView | None:
        async with self._session() as session:
            row = (
                await session.execute(
                    self._views()
                    .where(
                        models.TraceImport.agent_id == agent_id,
                        models.TraceImport.created_by.is_(None),
                    )
                    .order_by(models.TraceImport.id.desc())
                    .limit(1)
                )
            ).one_or_none()
        newest = _view(*row) if row is not None else None
        if (
            newest is None
            or newest.status is not TraceImportStatus.FAILED
            or newest.error != IMPORT_STOPPED_ERROR
        ):
            return None
        return newest

    async def get(self, agent_id: int, import_id: int) -> TraceImportView:
        async with self._session() as session:
            return await self._one(session, agent_id, import_id)

    async def recent(self, agent_id: int, limit: int = 20) -> list[TraceImportView]:
        async with self._session() as session:
            rows = await session.execute(
                self._views()
                .where(models.TraceImport.agent_id == agent_id)
                .order_by(models.TraceImport.id.desc())
                .limit(limit)
            )
            return [_view(*row) for row in rows.all()]

    async def stop(self, agent_id: int, import_id: int) -> TraceImportView:
        async with self._session() as session:
            current = await self._one(session, agent_id, import_id)
            if current.status is not TraceImportStatus.RUNNING:
                raise ImportNotActive(import_id, current.status, "a running import can be stopped")
            await session.execute(
                update(models.TraceImport)
                .where(
                    models.TraceImport.id == import_id,
                    models.TraceImport.status == TraceImportStatus.RUNNING.value,
                )
                .values(status=TraceImportStatus.STOPPING.value)
            )
            await session.commit()
            return await self._one(session, agent_id, import_id)

    async def restart(self, agent_id: int, import_id: int, holder: str) -> TraceImportView:
        async with self._session() as session:
            current = await self._one(session, agent_id, import_id)
            if current.status not in RESTARTABLE:
                raise ImportNotActive(
                    import_id, current.status, "a failed or stopped import can be continued"
                )
            await _refuse_second(session, agent_id)
            await session.execute(
                update(models.TraceImport)
                .where(models.TraceImport.id == import_id)
                .values(
                    status=TraceImportStatus.RUNNING.value,
                    error=None,
                    finished_at=None,
                    lease_holder=holder,
                    lease_expires_at=_lease(),
                )
            )
            await session.commit()
            return await self._one(session, agent_id, import_id)

    async def job(self, import_id: int) -> ImportJob:
        async with self._session() as session:
            found = (
                await session.execute(
                    select(models.TraceImport, models.TraceSource.provider)
                    .join(
                        models.TraceSource,
                        models.TraceSource.id == models.TraceImport.trace_source_id,
                    )
                    .join(models.Agent, models.Agent.id == models.TraceImport.agent_id)
                    .join(models.Workspace, models.Workspace.id == models.Agent.workspace_id)
                    .where(
                        models.TraceImport.id == import_id,
                        models.Workspace.tenant_id == self._tenant_id,
                    )
                )
            ).one_or_none()
            if found is None:
                raise UnknownTraceImport(import_id)
            row, provider = found
            return ImportJob(
                id=row.id,
                agent_id=row.agent_id,
                trace_source_id=row.trace_source_id,
                provider=TraceProvider(provider),
                project=row.project,
                trace_filter=row.trace_filter,
                since=row.since,
                until=row.until,
                resume_from=row.resume_from,
                resume_trace_ids=list(row.resume_trace_ids),
            )

    async def advance(
        self,
        import_id: int,
        holder: str,
        *,
        resume_from: datetime,
        resume_trace_ids: list[str],
        traces: int,
        spans: int,
        sample_session: str | None,
    ) -> TraceImportStatus | None:
        async with self._session() as session:
            status = await session.scalar(
                update(models.TraceImport)
                .where(
                    models.TraceImport.id == import_id,
                    models.TraceImport.lease_holder == holder,
                    models.TraceImport.status.in_(ACTIVE),
                )
                .values(
                    resume_from=resume_from,
                    resume_trace_ids=resume_trace_ids,
                    traces=models.TraceImport.traces + traces,
                    spans=models.TraceImport.spans + spans,
                    lease_expires_at=_lease(),
                    **({"sample_session": sample_session} if sample_session else {}),
                )
                .returning(models.TraceImport.status)
            )
            await session.commit()
        return TraceImportStatus(status) if status is not None else None

    async def renew(self, import_id: int, holder: str) -> TraceImportStatus | None:
        async with self._session() as session:
            status = await session.scalar(
                update(models.TraceImport)
                .where(
                    models.TraceImport.id == import_id,
                    models.TraceImport.lease_holder == holder,
                    models.TraceImport.status.in_(ACTIVE),
                )
                .values(lease_expires_at=_lease())
                .returning(models.TraceImport.status)
            )
            await session.commit()
        return TraceImportStatus(status) if status is not None else None

    async def finish(
        self, import_id: int, holder: str, status: TraceImportStatus, error: str | None = None
    ) -> None:
        async with self._session() as session:
            await session.execute(
                update(models.TraceImport)
                .where(
                    models.TraceImport.id == import_id, models.TraceImport.lease_holder == holder
                )
                .values(
                    status=status.value,
                    error=error,
                    finished_at=func.now(),
                    lease_holder=None,
                    lease_expires_at=None,
                )
            )
            await session.commit()


async def reap_imports(session_factory: async_sessionmaker[AsyncSession]) -> list[int]:
    async with tenant_session(session_factory, ALL_TENANTS) as session:
        reaped = await session.scalars(
            update(models.TraceImport)
            .where(
                models.TraceImport.status.in_(ACTIVE),
                models.TraceImport.lease_expires_at < datetime.now(UTC),
            )
            .values(
                status=TraceImportStatus.FAILED.value,
                error=IMPORT_STOPPED_ERROR,
                finished_at=func.now(),
                lease_holder=None,
                lease_expires_at=None,
            )
            .returning(models.TraceImport.id)
        )
        ids = list(reaped.all())
        await session.commit()
    return ids


async def tenant_of_import(
    session_factory: async_sessionmaker[AsyncSession], import_id: int
) -> str:
    async with tenant_session(session_factory, ALL_TENANTS) as session:
        tenant_id = await session.scalar(
            select(models.Workspace.tenant_id)
            .join(models.Agent, models.Agent.workspace_id == models.Workspace.id)
            .join(models.TraceImport, models.TraceImport.agent_id == models.Agent.id)
            .where(models.TraceImport.id == import_id)
        )
    if tenant_id is None:
        raise UnknownTraceImport(import_id)
    return tenant_id
