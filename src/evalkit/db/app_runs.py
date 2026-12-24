from datetime import datetime
from itertools import batched

from pydantic import BaseModel
from sqlalchemy import ColumnElement, and_, delete, func, not_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from evalkit.contracts.enums import RunKind, TrajectorySource, TrajectoryStatus
from evalkit.contracts.esf import MappingDocument
from evalkit.contracts.harness import RunListItem
from evalkit.contracts.settings import AgentSettings
from evalkit.core.app_runs import HARNESS_FIELDS, UNSTORED_NOTE, AppSession, SavedRun
from evalkit.core.traces.mapping import SDK_ROOT_ATTRIBUTE
from evalkit.core.traces.raw import RawSpan
from evalkit.db import models
from evalkit.db.mappings import active_mapping
from evalkit.db.runs import (
    eval_run_ids,
    eval_session_ids,
    insert_agent_run,
    publish_agent_run_evaluations,
)
from evalkit.db.session import ALL_TENANTS, tenant_session
from evalkit.db.spans import LOCK_TRACES, is_failed_root, read_trace_heads
from evalkit.store.base import AgentRunRecord, EvaluationRow


# An app run stored without a trajectory is read again when a pass lists it:
# its mapping may have been fixed, or the harness may have it now.
def is_unread_app_run() -> ColumnElement[bool]:
    return and_(
        models.AgentRun.kind == RunKind.APP.value,
        models.AgentRun.trajectory_status == TrajectoryStatus.UNAVAILABLE.value,
    )


# Postgres takes at most 65,535 parameters in one statement.
RUN_IDS_PER_QUERY = 10_000


class StoredAgent(BaseModel):
    tenant_id: str
    agent_id: int
    cron: str


async def agents_with_app_runs(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[StoredAgent]:
    async with tenant_session(session_factory, ALL_TENANTS) as session:
        rows = await session.execute(
            select(models.Workspace.tenant_id, models.Agent.id, models.Agent.config)
            .join(models.Workspace, models.Workspace.id == models.Agent.workspace_id)
            .where(
                or_(
                    models.Agent.trajectory_source == TrajectorySource.OTEL.value,
                    and_(
                        models.Agent.harness_url.is_not(None),
                        models.Workspace.owner_user_id.is_(None),
                    ),
                ),
                models.Agent.archived_at.is_(None),
                models.Workspace.archived_at.is_(None),
            )
            .order_by(models.Agent.id)
        )
        return [
            StoredAgent(
                tenant_id=tenant_id,
                agent_id=agent_id,
                cron=AgentSettings.model_validate(config or {}).app_runs_cron,
            )
            for tenant_id, agent_id, config in rows.all()
        ]


APP_RUNS_TICK = "app-runs"


async def read_last_tick(session_factory: async_sessionmaker[AsyncSession]) -> datetime | None:
    async with tenant_session(session_factory, ALL_TENANTS) as session:
        return await session.scalar(
            select(models.JobTick.ticked_at).where(models.JobTick.name == APP_RUNS_TICK)
        )


async def save_last_tick(session_factory: async_sessionmaker[AsyncSession], at: datetime) -> None:
    statement = insert(models.JobTick).values(name=APP_RUNS_TICK, ticked_at=at)
    async with tenant_session(session_factory, ALL_TENANTS) as session:
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["name"],
                set_={"ticked_at": func.greatest(models.JobTick.ticked_at, at)},
            )
        )
        await session.commit()


class PgAppRunStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], tenant_id: str):
        self._sessions = session_factory
        self._tenant_id = tenant_id

    def _session(self):
        return tenant_session(self._sessions, self._tenant_id)

    async def cursor(self, agent_id: int) -> datetime:
        async with self._session() as session:
            return (
                await session.execute(
                    select(models.Agent.app_runs_stored_until).where(models.Agent.id == agent_id)
                )
            ).scalar_one()

    async def move_cursor(self, agent_id: int, to: datetime) -> None:
        async with self._session() as session:
            await session.execute(
                update(models.Agent)
                .where(models.Agent.id == agent_id)
                .values(app_runs_stored_until=to)
            )
            await session.commit()

    async def active_mapping(self, agent_id: int) -> MappingDocument | None:
        async with self._session() as session:
            found = await active_mapping(session, agent_id)
        return MappingDocument.model_validate(found.mapping) if found else None

    async def list_unsessioned_traces(
        self, agent_id: int, received_after: datetime
    ) -> dict[str, datetime]:
        span = models.Span
        touched = (
            select(span.trace_id)
            .where(
                span.agent_id == agent_id,
                span.received_at > received_after,
                span.session_id.is_(None),
            )
            .distinct()
        )
        async with self._session() as session:
            rows = await session.execute(
                select(span.trace_id, func.max(span.received_at))
                .where(span.agent_id == agent_id, span.trace_id.in_(touched))
                .group_by(span.trace_id)
                .having(func.count(span.session_id) == 0)
            )
            return {trace_id: received for trace_id, received in rows.all()}

    async def read_trace_heads(
        self, agent_id: int, trace_ids: list[str], keys: set[str]
    ) -> list[RawSpan]:
        heads: list[RawSpan] = []
        async with self._session() as session:
            for batch in batched(trace_ids, RUN_IDS_PER_QUERY):
                heads += await read_trace_heads(session, agent_id, list(batch), keys)
        return heads

    async def set_trace_sessions(self, agent_id: int, trace_ids: list[str]) -> int:
        span = models.Span
        assigned = 0
        async with self._session() as session:
            for batch in batched(sorted(trace_ids), RUN_IDS_PER_QUERY):
                names = [f"spans:{agent_id}:{trace_id}" for trace_id in batch]
                await session.execute(LOCK_TRACES, {"names": names})
                still = (
                    select(span.trace_id)
                    .where(span.agent_id == agent_id, span.trace_id.in_(batch))
                    .group_by(span.trace_id)
                    .having(func.count(span.session_id) == 0)
                )
                open_traces = list((await session.scalars(still)).all())
                await session.execute(
                    update(span)
                    .where(span.agent_id == agent_id, span.trace_id.in_(open_traces))
                    .values(session_id=span.trace_id)
                )
                assigned += len(open_traces)
            await session.commit()
        return assigned

    async def list_app_sessions(self, agent_id: int, received_after: datetime) -> list[AppSession]:
        span = models.Span
        touched = (
            select(span.session_id)
            .where(
                span.agent_id == agent_id,
                span.received_at > received_after,
                span.session_id.is_not(None),
                span.session_id.not_in(eval_run_ids(agent_id)),
            )
            .distinct()
        )
        async with self._session() as session:
            rows = (
                await session.execute(
                    select(
                        span.session_id,
                        func.min(span.start_time).label("started"),
                        func.max(span.end_time).label("ended"),
                        func.max(span.received_at).label("received"),
                    )
                    .where(span.agent_id == agent_id, span.session_id.in_(touched))
                    .group_by(span.session_id)
                )
            ).all()
            roots = (
                await session.execute(
                    select(span.session_id, span.name, span.attributes, span.status_code)
                    .where(
                        span.agent_id == agent_id,
                        span.session_id.in_(touched),
                        span.parent_span_id.is_(None),
                    )
                    .order_by(span.start_time)
                )
            ).all()
        titles: dict[str, str] = {}
        failed: set[str] = set()
        from_sdk: set[str] = set()
        for session_id, name, attributes, status_code in roots:
            titles.setdefault(session_id, name)
            if is_failed_root(status_code, attributes):
                failed.add(session_id)
            if attributes.get(SDK_ROOT_ATTRIBUTE):
                from_sdk.add(session_id)
        return [
            AppSession(
                session_id=row.session_id,
                started_at=row.started,
                ended_at=row.ended,
                last_received_at=row.received,
                failed=row.session_id in failed,
                title=titles.get(row.session_id),
                from_sdk_run=row.session_id in from_sdk,
            )
            for row in rows
        ]

    async def stored_run_ids(self, agent_id: int, run_ids: list[str]) -> set[str]:
        stored: set[str] = set()
        async with self._session() as session:
            for batch in batched(run_ids, RUN_IDS_PER_QUERY):
                found = await session.scalars(
                    select(models.AgentRun.harness_run_id).where(
                        models.AgentRun.agent_id == agent_id,
                        models.AgentRun.harness_run_id.in_(batch),
                        not_(is_unread_app_run()),
                    )
                )
                stored.update(found.all())
        return stored

    async def stored_run_times(self, agent_id: int, run_ids: list[str]) -> dict[str, datetime]:
        times: dict[str, datetime] = {}
        async with self._session() as session:
            for batch in batched(run_ids, RUN_IDS_PER_QUERY):
                rows = await session.execute(
                    select(models.AgentRun.harness_run_id, models.AgentRun.updated_at).where(
                        models.AgentRun.agent_id == agent_id,
                        models.AgentRun.kind == RunKind.APP.value,
                        models.AgentRun.trajectory_status == TrajectoryStatus.VALID.value,
                        models.AgentRun.harness_run_id.in_(batch),
                    )
                )
                times.update((run_id, updated) for run_id, updated in rows.all())
        return times

    async def stored_session_times(
        self, agent_id: int, session_ids: list[str]
    ) -> dict[str, datetime]:
        times: dict[str, datetime] = {}
        async with self._session() as session:
            for batch in batched(session_ids, RUN_IDS_PER_QUERY):
                rows = await session.execute(
                    select(models.AgentRun.session_id, func.max(models.AgentRun.started_at))
                    .where(
                        models.AgentRun.agent_id == agent_id,
                        models.AgentRun.kind == RunKind.APP.value,
                        models.AgentRun.session_id.in_(batch),
                    )
                    .group_by(models.AgentRun.session_id)
                )
                times.update((session_id, started) for session_id, started in rows.all())
        return times

    # Runs stored before evalkit kept their owner and session start get them
    # when a pass lists them again. The run itself has not changed, so its
    # updated_at stays.
    async def fill_harness_fields(self, agent_id: int, items: list[RunListItem]) -> None:
        run = models.AgentRun
        columns = {name: getattr(run, name) for name in HARNESS_FIELDS}
        listed = {item.run_id: item for item in items}
        async with self._session() as session:
            for batch in batched(listed, RUN_IDS_PER_QUERY):
                rows = await session.execute(
                    select(run.id, run.harness_run_id, *columns.values()).where(
                        run.agent_id == agent_id,
                        run.kind == RunKind.APP.value,
                        run.harness_run_id.in_(batch),
                        or_(*(column.is_(None) for column in columns.values())),
                    )
                )
                for row in rows.mappings().all():
                    item = listed[row["harness_run_id"]]
                    missing = {
                        name: value
                        for name in columns
                        if row[name] is None and (value := getattr(item, name)) is not None
                    }
                    if missing:
                        await session.execute(
                            update(run)
                            .where(run.id == row["id"])
                            .values(
                                **missing, started_at=item.created_at, updated_at=run.updated_at
                            )
                        )
            await session.commit()

    async def eval_run_ids(self, agent_id: int, run_ids: list[str]) -> set[str]:
        evals: set[str] = set()
        async with self._session() as session:
            for batch in batched(run_ids, RUN_IDS_PER_QUERY):
                found = await session.scalars(
                    eval_run_ids(agent_id).where(models.AgentRun.harness_run_id.in_(batch))
                )
                evals.update(found.all())
        return evals

    async def eval_session_ids(self, agent_id: int, session_ids: list[str]) -> set[str]:
        evals: set[str] = set()
        async with self._session() as session:
            for batch in batched(session_ids, RUN_IDS_PER_QUERY):
                found = await session.scalars(
                    eval_session_ids(agent_id).where(models.AgentRun.session_id.in_(batch))
                )
                evals.update(session_id for session_id in found.all() if session_id is not None)
        return evals

    async def save(self, agent_id: int, run: AgentRunRecord, rows: list[EvaluationRow]) -> SavedRun:
        async with self._session() as session:
            earlier = await self._run_to_replace(session, agent_id, run)
            if (
                earlier is not None
                and earlier.harness_run_id != run.harness_run_id
                and earlier.started_at > run.started_at
            ):
                return SavedRun(stored=False, older_than_stored=True)
            if earlier is not None:
                replaced = earlier.trajectory_key
                unstored = (
                    earlier.harness_run_id == run.harness_run_id
                    and earlier.trajectory_status == TrajectoryStatus.UNAVAILABLE.value
                    and (earlier.trajectory_note or "").startswith(UNSTORED_NOTE)
                )
                for column, value in run.model_dump().items():
                    setattr(earlier, column, value)
                earlier.updated_at = func.now()
                await session.execute(
                    delete(models.Evaluation).where(models.Evaluation.agent_run_id == earlier.id)
                )
                await publish_agent_run_evaluations(session, earlier.id, rows)
                await session.commit()
                return SavedRun(
                    stored=True, replaced_trajectory_key=replaced, replaced_unstored_run=unstored
                )
            agent_run_id = await insert_agent_run(session, agent_id, run, RunKind.APP)
            if agent_run_id is None:
                return SavedRun(stored=False)
            await publish_agent_run_evaluations(session, agent_run_id, rows)
            await session.commit()
            return SavedRun(stored=True)

    async def _run_to_replace(
        self, session: AsyncSession, agent_id: int, run: AgentRunRecord
    ) -> models.AgentRun | None:
        same_run = and_(
            models.AgentRun.harness_run_id == run.harness_run_id,
            models.AgentRun.kind == RunKind.APP.value,
            models.AgentRun.trajectory_status.in_(
                [TrajectoryStatus.UNAVAILABLE.value, TrajectoryStatus.VALID.value]
            ),
        )
        earlier_run_of_session = and_(
            models.AgentRun.session_id == run.session_id,
            models.AgentRun.session_id.is_not(None),
            models.AgentRun.kind == RunKind.APP.value,
            models.AgentRun.harness_run_id != run.harness_run_id,
        )
        return await session.scalar(
            select(models.AgentRun)
            .where(models.AgentRun.agent_id == agent_id, or_(same_run, earlier_run_of_session))
            .order_by(models.AgentRun.id)
            .limit(1)
            .with_for_update()
        )
