import asyncio
import logging
import os
import signal
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from procrastinate import Blueprint
from starlette.datastructures import State

from evalkit.api.access import build_tenant_stores
from evalkit.api.deps import build_tenant_endpoint_rule
from evalkit.api.trace_imports import import_new_traces
from evalkit.core.agents import AgentDefinition
from evalkit.core.app_runs import HARNESS_RETRY, AppRunDeps
from evalkit.core.costmap import load_cost_map
from evalkit.core.endpoints import check_endpoint
from evalkit.core.guarded import GuardedTransport
from evalkit.core.harness import HARNESS_LIMITS, HarnessClient
from evalkit.core.retry import RetryTransport
from evalkit.db.agents import AgentStore
from evalkit.db.app_runs import PgAppRunStore
from evalkit.db.session import verify_schema
from evalkit.jobs.app import EVALKIT_QUEUES, build_job_app
from evalkit.jobs.app_runs import SERVICES, AppRunServices

LOGGER = logging.getLogger(__name__)

SHUTDOWN_SECONDS = 30


def app_run_services(state: State) -> AppRunServices:
    def deps(tenant_id: str) -> AppRunDeps:
        stores = build_tenant_stores(state, tenant_id)

        async def harness(agent: AgentDefinition) -> HarnessClient:
            assert agent.harness_url is not None
            rule = await build_tenant_endpoint_rule(state, tenant_id)
            await check_endpoint(agent.harness_url, rule=rule)
            transport = stores.deps.harness_transport or GuardedTransport(
                rule, limits=HARNESS_LIMITS
            )
            return HarnessClient(
                agent,
                await stores.keys.agent_key(agent),
                transport=RetryTransport(transport, HARNESS_RETRY),
            )

        async def import_traces(agent: AgentDefinition, cursor: datetime, now: datetime) -> None:
            await import_new_traces(
                state,
                stores,
                agent,
                cursor,
                now,
                rule=await build_tenant_endpoint_rule(state, tenant_id),
            )

        return AppRunDeps(
            store=PgAppRunStore(state.session_factory, tenant_id),
            sessions=stores.sessions,
            blob_store=stores.blob,
            cost_map=load_cost_map(state.cfg.cost_map),
            settle_seconds=stores.sessions.settle_seconds,
            harness=harness,
            import_traces=import_traces,
        )

    async def agent(tenant_id: str, agent_id: int) -> AgentDefinition:
        return await AgentStore(state.session_factory, tenant_id).get_by_id(agent_id)

    return AppRunServices(session_factory=state.session_factory, deps=deps, agent=agent)


def stop_if_worker_died(task: asyncio.Task) -> None:
    if task.cancelled() or task.exception() is None:
        return
    LOGGER.critical("the job worker stopped; shutting the server down", exc_info=task.exception())
    os.kill(os.getpid(), signal.SIGTERM)


async def run_worker(
    state: State,
    *,
    queues: Sequence[str] = EVALKIT_QUEUES,
    blueprints: Mapping[str, Blueprint] | None = None,
    additional_context: Mapping[str, Any] | None = None,
) -> None:
    await verify_schema(state.cfg.db.url)
    job_app = build_job_app(state.session_factory.kw["bind"].url, state.cfg.worker)
    for namespace, blueprint in (blueprints or {}).items():
        job_app.add_tasks_from(blueprint, namespace=namespace)
    async with job_app.open_async():
        await job_app.run_worker_async(
            queues=list(queues),
            additional_context={**(additional_context or {}), SERVICES: app_run_services(state)},
        )
    await state.session_factory.kw["bind"].dispose()


@asynccontextmanager
async def embedded_worker(state: State) -> AsyncIterator[None]:
    if not state.cfg.worker.embedded:
        yield
        return
    job_app = build_job_app(state.session_factory.kw["bind"].url, state.cfg.worker)
    async with job_app.open_async():
        worker = asyncio.create_task(
            job_app.run_worker_async(
                queues=list(EVALKIT_QUEUES),
                install_signal_handlers=False,
                additional_context={SERVICES: app_run_services(state)},
            )
        )
        worker.add_done_callback(stop_if_worker_died)
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.wait([worker], timeout=SHUTDOWN_SECONDS)
