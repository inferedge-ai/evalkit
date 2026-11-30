import asyncio
import dataclasses
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from procrastinate import App, testing

from evalkit.config import WorkerConfig
from evalkit.db.agents import AgentStore
from evalkit.db.app_runs import PgAppRunStore, read_last_tick
from evalkit.jobs import app_runs as app_runs_job
from evalkit.jobs.app import build_job_app
from evalkit.jobs.app_runs import SERVICES, STORE_TASK, TICK_TASK, AppRunServices, store, tick
from tests.app_run_world import session_spans


@dataclass
class Context:
    app: App
    additional_context: dict[str, Any]


def job_app(world):
    connector = testing.InMemoryConnector()
    app = build_job_app(world.factory.kw["bind"].url, WorkerConfig(), connector=connector)

    async def agent(tenant_id: str, agent_id: int):
        assert tenant_id == "default"
        return {a.id: a for a in (world.agent, world.harness_agent)}[agent_id]

    services = AppRunServices(
        session_factory=world.factory, deps=lambda tenant_id: world.deps, agent=agent
    )
    return app, connector, {SERVICES: services}


def waiting(connector) -> list[tuple[str, dict]]:
    return [
        (job["task_name"], job["args"])
        for job in connector.jobs.values()
        if job["status"] == "todo"
    ]


async def test_two_ticks_leave_one_waiting_pass_per_agent(app_run_world):
    app, connector, context = job_app(app_run_world)
    async with app.open_async():
        await tick(Context(app, context), 0)
        await tick(Context(app, context), 300)
    assert waiting(connector) == [
        (STORE_TASK, {"tenant_id": "default", "agent_id": agent.id})
        for agent in (app_run_world.agent, app_run_world.harness_agent)
    ]


async def test_the_worker_stores_the_app_runs_a_tick_asks_for(app_run_world):
    await app_run_world.spans.upsert(app_run_world.agent.id, session_spans("chat-1", "a"))
    app_run_world.add_run("h-1", minutes_ago=10)
    app_run_world.at = datetime.now(UTC) + timedelta(seconds=60)
    app, connector, context = job_app(app_run_world)
    async with app.open_async():
        await app.configure_task(TICK_TASK).defer_async(timestamp=0)
        # One job at a time: with wait=False a second idle slot would stop the
        # worker before the tick has deferred the pass.
        await app.run_worker_async(
            wait=False, concurrency=1, install_signal_handlers=False, additional_context=context
        )
    stored = {(run.kind, run.harness_run_id) for run in await app_run_world.runs()}
    assert stored == {("app", "chat-1"), ("app", "h-1")}
    assert waiting(connector) == []


async def test_a_tick_defers_only_the_agents_whose_schedule_matches_its_minute(
    app_run_world, session_factory
):
    world = app_run_world
    await AgentStore(session_factory, "default").edit(
        world.harness_agent.ref,
        settings=world.harness_agent.settings.model_copy(update={"app_runs_cron": "0 * * * *"}),
    )
    app, connector, context = job_app(world)
    four_past = int(datetime(2026, 11, 25, 10, 4, tzinfo=UTC).timestamp())
    five_past = int(datetime(2026, 11, 25, 10, 5, tzinfo=UTC).timestamp())
    on_the_hour = int(datetime(2026, 11, 25, 11, 0, tzinfo=UTC).timestamp())
    async with app.open_async():
        await tick(Context(app, context), four_past)
        assert waiting(connector) == []
        await tick(Context(app, context), five_past)
        assert [args["agent_id"] for _, args in waiting(connector)] == [world.agent.id]
        await tick(Context(app, context), on_the_hour)
    assert [args["agent_id"] for _, args in waiting(connector)] == [
        world.agent.id,
        world.harness_agent.id,
    ]


async def test_a_late_tick_makes_up_for_the_minutes_no_tick_ran(app_run_world, session_factory):
    world = app_run_world
    await AgentStore(session_factory, "default").edit(
        world.harness_agent.ref,
        settings=world.harness_agent.settings.model_copy(update={"app_runs_cron": "0 * * * *"}),
    )
    app, connector, context = job_app(world)
    before_the_hour = int(datetime(2026, 11, 25, 10, 58, tzinfo=UTC).timestamp())
    three_past = int(datetime(2026, 11, 25, 11, 3, tzinfo=UTC).timestamp())
    four_past = int(datetime(2026, 11, 25, 11, 4, tzinfo=UTC).timestamp())
    days_later = int(datetime(2026, 11, 28, 11, 30, tzinfo=UTC).timestamp())
    async with app.open_async():
        await tick(Context(app, context), before_the_hour)
        assert waiting(connector) == []
        await tick(Context(app, context), three_past)
        both = [world.agent.id, world.harness_agent.id]
        assert [args["agent_id"] for _, args in waiting(connector)] == both
        connector.jobs.clear()
        await tick(Context(app, context), four_past)
        assert waiting(connector) == []
        await tick(Context(app, context), before_the_hour)
        assert waiting(connector) == []
        assert await read_last_tick(session_factory) == datetime.fromtimestamp(four_past, UTC)
        await tick(Context(app, context), days_later)
        assert [args["agent_id"] for _, args in waiting(connector)] == both


def test_the_tick_is_taken_before_waiting_passes(app_run_world):
    app, _, _ = job_app(app_run_world)
    assert app.tasks[TICK_TASK].priority > app.tasks[STORE_TASK].priority


class StallingStore(PgAppRunStore):
    stall_at: int | None = None
    saves = 0

    async def save(self, agent_id, run, rows):
        self.saves += 1
        if self.saves == self.stall_at:
            await asyncio.sleep(3600)
        return await super().save(agent_id, run, rows)


def stall_second_save(world, monkeypatch) -> StallingStore:
    stalling = StallingStore(world.factory, "default")
    stalling.stall_at = 2
    world.deps = dataclasses.replace(world.deps, store=stalling)
    monkeypatch.setattr(app_runs_job, "PASS_TIMEOUT_SECONDS", 1)
    return stalling


async def test_a_harness_pass_that_runs_out_of_time_keeps_what_it_stored(
    app_run_world, monkeypatch
):
    world = app_run_world
    for index, minutes in enumerate((30, 20, 10), start=1):
        world.add_run(f"r{index}", minutes_ago=minutes)
    stalling = stall_second_save(world, monkeypatch)
    app, _, context = job_app(world)
    await store(Context(app, context), "default", world.harness_agent.id)
    assert [run.harness_run_id for run in await world.runs()] == ["r1"]
    assert await world.cursor(world.harness_agent.id) == world.harness.runs["r1"]["created_at"]
    stalling.stall_at = None
    await store(Context(app, context), "default", world.harness_agent.id)
    assert [run.harness_run_id for run in await world.runs()] == ["r1", "r2", "r3"]


async def test_a_session_pass_that_runs_out_of_time_keeps_what_it_stored(
    app_run_world, monkeypatch
):
    world = app_run_world
    for index, trace in enumerate("abc", start=1):
        await world.spans.upsert(world.agent.id, session_spans(f"chat-{index}", trace))
    world.at = datetime.now(UTC) + timedelta(seconds=60)
    start = await world.cursor(world.agent.id)
    stalling = stall_second_save(world, monkeypatch)
    app, _, context = job_app(world)
    await store(Context(app, context), "default", world.agent.id)
    [first] = await world.runs()
    assert first.harness_run_id == "chat-1"
    reached = await world.cursor(world.agent.id)
    assert start < reached < datetime.now(UTC)
    stalling.stall_at = None
    await store(Context(app, context), "default", world.agent.id)
    assert [run.harness_run_id for run in await world.runs()] == ["chat-1", "chat-2", "chat-3"]
    assert await world.cursor(world.agent.id) > reached
