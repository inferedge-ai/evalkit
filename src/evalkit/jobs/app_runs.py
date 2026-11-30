import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from croniter import croniter
from procrastinate import Blueprint, JobContext
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from evalkit.core.agents import AgentDefinition
from evalkit.core.app_runs import AppRunDeps, store_app_runs
from evalkit.db.app_runs import agents_with_app_runs, read_last_tick, save_last_tick

LOGGER = logging.getLogger(__name__)

TICK_CRON = "* * * * *"
PASS_TIMEOUT_SECONDS = 600
TICK_LOCK = "app-runs-tick"
TICK_PRIORITY = 1
TICK_INTERVAL = timedelta(minutes=1)
MAX_TICK_CATCH_UP = timedelta(hours=24)
SERVICES = "app_runs"
NAMESPACE = "app_runs"
STORE_TASK = f"{NAMESPACE}:store"
TICK_TASK = f"{NAMESPACE}:tick"


@dataclass(frozen=True)
class AppRunServices:
    session_factory: async_sessionmaker[AsyncSession]
    deps: Callable[[str], AppRunDeps]
    agent: Callable[[str, int], Awaitable[AgentDefinition]]


def agent_lock(agent_id: int) -> str:
    return f"app-runs:{agent_id}"


async def store(context: JobContext, tenant_id: str, agent_id: int) -> None:
    services: AppRunServices = context.additional_context[SERVICES]
    agent = await services.agent(tenant_id, agent_id)
    # One pass gets a time budget, so a slow harness or a long backlog cannot
    # keep a worker slot from the other agents. What it stored stays stored.
    try:
        async with asyncio.timeout(PASS_TIMEOUT_SECONDS):
            result = await store_app_runs(services.deps(tenant_id), agent)
    except TimeoutError:
        LOGGER.warning(
            "storing app runs of agent %s stopped after %s seconds; the next pass carries on",
            agent.ref,
            PASS_TIMEOUT_SECONDS,
        )
        return
    LOGGER.log(
        logging.WARNING if result.stopped else logging.INFO,
        "stored app runs of agent %s: %s stored, %s not finished yet, %s failed%s",
        agent.ref,
        result.stored,
        result.waiting,
        result.failed,
        f"; stopped: {result.stopped}" if result.stopped else "",
    )


def is_due(cron: str, after: datetime, until: datetime) -> bool:
    return croniter(cron, after).get_next(datetime) <= until


async def tick(context: JobContext, timestamp: int) -> None:
    services: AppRunServices = context.additional_context[SERVICES]
    minute = datetime.fromtimestamp(timestamp, UTC)
    # Ticks that were skipped while the worker was busy or down are made up
    # for: a schedule is due when it matched any minute since the last tick
    # that ran, looking back a day at most. One tick defers an agent once.
    last = await read_last_tick(services.session_factory)
    after = max(last, minute - MAX_TICK_CATCH_UP) if last else minute - TICK_INTERVAL
    for agent in await agents_with_app_runs(services.session_factory):
        if not is_due(agent.cron, after, minute):
            continue
        lock = agent_lock(agent.agent_id)
        # A pass for this agent is already waiting: one is enough.
        try:
            await context.app.configure_task(STORE_TASK, lock=lock, queueing_lock=lock).defer_async(
                tenant_id=agent.tenant_id, agent_id=agent.agent_id
            )
        except AlreadyEnqueued:
            continue
    await save_last_tick(services.session_factory, minute)


# A blueprint joins one app only, so every app gets its own.
def build_blueprint() -> Blueprint:
    blueprint = Blueprint()
    blueprint.task(name="store", pass_context=True)(store)
    blueprint.periodic(cron=TICK_CRON)(
        blueprint.task(
            name="tick",
            lock=TICK_LOCK,
            queueing_lock=TICK_LOCK,
            priority=TICK_PRIORITY,
            pass_context=True,
        )(tick)
    )
    return blueprint
