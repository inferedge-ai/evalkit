import dataclasses
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, event, update

from evalkit.contracts.enums import RunKind, RunStatus
from evalkit.core import app_runs, pull
from evalkit.core.blob import trajectory_key
from evalkit.db.agents import AgentStore
from evalkit.db.app_runs import agents_with_app_runs
from evalkit.db.models import AgentRun
from evalkit.db.runs import insert_agent_run
from evalkit.store.base import AgentRunRecord
from tests.db.test_app_runs import FlakyBlobStore


def app_run_ids(runs) -> list[str]:
    return [run.harness_run_id for run in runs if run.kind == "app"]


async def test_finished_runs_are_stored_and_a_running_one_waits(app_run_world):
    world = app_run_world
    world.add_run("r1", minutes_ago=30)
    world.add_run("r2", minutes_ago=20, status="running")
    world.add_run("r3", minutes_ago=10)
    first = await world.harness_pass()
    assert (first.stored, first.waiting, first.stopped) == (2, 1, None)
    runs = await world.runs()
    assert app_run_ids(runs) == ["r1", "r3"]
    [r1] = [run for run in runs if run.harness_run_id == "r1"]
    assert (r1.status, r1.answer, r1.trajectory_status) == (
        "completed",
        "The answer is 42.",
        "valid",
    )
    assert r1.title == "run r1" and r1.trajectory_key == trajectory_key(r1.agent_id, "r1")
    gauges = await world.gauges(r1.id)
    assert gauges["gauge_total_tool_calls"] is not None and "gauge_judge_cost_usd" not in gauges
    assert await world.cursor(r1.agent_id) == world.harness.runs["r2"]["created_at"]
    del world.harness.runs["r2"]["status"]
    second = await world.harness_pass()
    assert (second.stored, second.waiting) == (1, 0)
    assert app_run_ids(await world.runs()) == ["r1", "r3", "r2"]
    third = await world.harness_pass()
    assert third.stored == 0


async def test_a_newer_run_of_a_stored_session_replaces_its_row(app_run_world):
    world = app_run_world
    world.add_run("m1", minutes_ago=30, session_id="chat-9")
    await world.harness_pass()
    [before] = await world.runs()
    old_key = before.trajectory_key
    world.add_run("m2", minutes_ago=5, session_id="chat-9")
    result = await world.harness_pass()
    [after] = await world.runs()
    assert result.stored == 1
    assert (after.id, after.harness_run_id, after.session_id) == (before.id, "m2", "chat-9")
    assert after.trajectory_key == trajectory_key(after.agent_id, "m2")
    assert not await world.deps.blob_store.object_exists(old_key)
    assert await world.deps.blob_store.object_exists(after.trajectory_key)
    assert len(await world.gauges(after.id)) == len(await world.gauges(before.id))


async def test_an_eval_run_on_the_harness_is_not_stored_as_an_app_run(app_run_world):
    world = app_run_world
    world.add_run("e1", minutes_ago=10)
    async with world.factory() as s:
        await insert_agent_run(
            s,
            world.harness_agent.id,
            AgentRunRecord(
                harness_run_id="e1", status=RunStatus.COMPLETED, started_at=datetime.now(UTC)
            ),
            RunKind.EVAL,
        )
        await s.commit()
    result = await world.harness_pass()
    assert result.stored == 0
    assert [run.kind for run in await world.runs()] == ["eval"]


async def test_a_harness_that_keeps_failing_stops_the_pass_and_the_next_one_catches_up(
    app_run_world,
):
    world = app_run_world
    world.add_run("r1", minutes_ago=10)
    start = await world.cursor(world.harness_agent.id)
    world.harness.down_with = 503
    failed = await world.harness_pass()
    assert failed.stored == 0 and "503" in failed.stopped
    assert world.harness.down_requests == 3
    assert await world.cursor(world.harness_agent.id) == start
    world.harness.down_with = None
    assert (await world.harness_pass()).stored == 1


async def test_a_run_without_a_trajectory_is_stored_as_unavailable(app_run_world):
    world = app_run_world
    world.add_run("r1", minutes_ago=10, no_trajectory=True)
    result = await world.harness_pass()
    [run] = await world.runs()
    assert result.stored == 1
    assert (run.status, run.trajectory_status, run.trajectory_key) == (
        "completed",
        "unavailable",
        None,
    )
    assert "404" in run.trajectory_note


async def test_a_run_still_running_after_a_day_is_passed_over(app_run_world):
    world = app_run_world
    world.add_run("stuck", minutes_ago=60, status="running")
    world.add_run("r1", minutes_ago=10)
    result = await world.harness_pass(days_later=2)
    assert (result.stored, result.waiting) == (1, 0)
    assert await world.cursor(world.harness_agent.id) > world.harness.runs["r1"]["created_at"]


async def test_a_pass_stores_at_most_the_agents_limit_and_the_next_carries_on(
    app_run_world, session_factory
):
    world = app_run_world
    world.harness_agent = await AgentStore(session_factory, "default").edit(
        world.harness_agent.ref,
        settings=world.harness_agent.settings.model_copy(update={"app_runs_per_pass": 2}),
    )
    for index, minutes in enumerate((30, 20, 10)):
        world.add_run(f"r{index}", minutes_ago=minutes)
    assert (await world.harness_pass()).stored == 2
    assert app_run_ids(await world.runs()) == ["r0", "r1"]
    assert (await world.harness_pass()).stored == 1


async def test_shared_harness_agents_have_app_runs_stored_and_personal_ones_do_not(
    app_run_world, session_factory
):
    stored = await agents_with_app_runs(session_factory)
    assert [(agent.agent_id, agent.cron) for agent in stored] == [
        (app_run_world.agent.id, "*/5 * * * *"),
        (app_run_world.harness_agent.id, "*/5 * * * *"),
    ]


async def test_a_harness_that_does_not_list_runs_has_nothing_stored(app_run_world):
    world = app_run_world
    world.add_run("r1", minutes_ago=10)
    world.harness.capabilities["provides"]["run_listing"] = False
    result = await world.harness_pass()
    assert (result.stored, result.stopped) == (0, app_runs.NO_RUN_LISTING)
    assert await world.runs() == []


async def test_a_harness_run_stored_without_a_trajectory_is_read_again_when_listed(
    app_run_world,
):
    world = app_run_world
    world.add_run("r1", minutes_ago=10, no_trajectory=True)
    await world.harness_pass()
    [unread] = await world.runs()
    del world.harness.runs["r1"]["no_trajectory"]
    assert (await world.harness_pass()).stored == 1
    [run] = await world.runs()
    assert (run.id, run.trajectory_status, run.trajectory_note) == (unread.id, "valid", None)
    assert (await world.harness_pass()).stored == 0


async def test_a_long_multi_line_title_is_stored_as_its_first_200_characters(app_run_world):
    world = app_run_world
    world.add_run("r1", minutes_ago=10)
    world.harness.titles["r1"] = "Build a dashboard " + "x" * 400 + "\nsecond line"
    assert (await world.harness_pass()).stored == 1
    [run] = await world.runs()
    assert len(run.title) == 200 and run.title.startswith("Build a dashboard x")


async def test_one_harness_run_that_cannot_be_stored_is_recorded_and_the_rest_are_stored(
    app_run_world,
):
    world = app_run_world
    blob = FlakyBlobStore()
    blob.refuse = {"r2"}
    world.deps = dataclasses.replace(world.deps, blob_store=blob)
    for index, minutes in enumerate((30, 20, 10), start=1):
        world.add_run(f"r{index}", minutes_ago=minutes)
    result = await world.harness_pass()
    assert (result.stored, result.failed, result.stopped) == (2, 1, None)
    runs = {run.harness_run_id: run for run in await world.runs()}
    assert runs["r2"].trajectory_status == "unavailable"
    assert runs["r2"].trajectory_note.startswith("evalkit could not store this run: OSError")
    assert await world.cursor(world.harness_agent.id) == world.harness.runs["r3"]["created_at"]


async def test_a_run_the_harness_cannot_serve_is_asked_again_and_the_others_are_stored(
    app_run_world,
):
    world = app_run_world
    world.add_run("r1", minutes_ago=30)
    world.add_run("r2", minutes_ago=20, trajectory_error=True)
    world.add_run("r3", minutes_ago=10)
    first = await world.harness_pass()
    assert (first.stored, first.failed, first.stopped) == (2, 1, None)
    assert app_run_ids(await world.runs()) == ["r1", "r3"]
    assert await world.cursor(world.harness_agent.id) == world.harness.runs["r2"]["created_at"]
    world.add_run("r4", minutes_ago=5)
    second = await world.harness_pass()
    assert (second.stored, second.failed, second.stopped) == (1, 1, None)
    later = await world.harness_pass(days_later=2)
    assert (later.stored, later.failed, later.stopped) == (0, 1, None)
    runs = {run.harness_run_id: run for run in await world.runs()}
    assert runs["r2"].trajectory_status == "unavailable" and "500" in runs["r2"].trajectory_note
    assert await world.cursor(world.harness_agent.id) == world.harness.runs["r2"]["created_at"]
    world.add_run("r5", minutes_ago=1)
    arrived = await world.harness_pass(days_later=2)
    assert (arrived.stored, arrived.failed, arrived.stopped) == (1, 1, None)
    runs = {run.harness_run_id: run for run in await world.runs()}
    assert runs["r2"].trajectory_status == "invalid" and "500" in runs["r2"].trajectory_note
    assert await world.cursor(world.harness_agent.id) > world.harness.runs["r4"]["created_at"]


async def test_three_runs_in_a_row_the_harness_cannot_serve_stop_the_pass(app_run_world):
    world = app_run_world
    for index, minutes in enumerate((40, 30, 20, 10), start=1):
        world.add_run(f"r{index}", minutes_ago=minutes, trajectory_error=True)
    start = await world.cursor(world.harness_agent.id)
    result = await world.harness_pass()
    assert (result.stored, result.failed) == (0, 3) and "500" in result.stopped
    assert await world.cursor(world.harness_agent.id) == start
    assert await world.runs() == []


async def test_three_old_runs_the_harness_never_serves_do_not_hold_the_runs_after_them(
    app_run_world,
):
    world = app_run_world
    day = 24 * 60
    for index in (1, 2, 3):
        world.add_run(f"r{index}", minutes_ago=3 * day - index, trajectory_error=True)
    world.add_run("r4", minutes_ago=3 * day - 4)
    start = datetime.now(UTC) - timedelta(days=4)
    await world.deps.store.move_cursor(world.harness_agent.id, start)
    first = await world.harness_pass()
    assert (first.stored, first.failed) == (0, 3) and "500" in first.stopped
    assert await world.cursor(world.harness_agent.id) == start
    second = await world.harness_pass()
    assert (second.stored, second.failed, second.stopped) == (1, 3, None)
    runs = {run.harness_run_id: run.trajectory_status for run in await world.runs()}
    assert runs == {"r1": "invalid", "r2": "invalid", "r3": "invalid", "r4": "valid"}
    assert (await world.harness_pass()).failed == 0


async def test_three_bad_runs_alone_are_tried_each_pass_and_given_up_when_a_run_is_stored(
    app_run_world,
):
    world = app_run_world
    day = 24 * 60
    for index in (1, 2, 3):
        world.add_run(f"r{index}", minutes_ago=3 * day - index, trajectory_error=True)
    start = datetime.now(UTC) - timedelta(days=4)
    await world.deps.store.move_cursor(world.harness_agent.id, start)
    first = await world.harness_pass()
    assert (first.stored, first.failed) == (0, 3) and "500" in first.stopped
    for _ in range(2):
        alone = await world.harness_pass()
        assert (alone.stored, alone.failed, alone.stopped) == (0, 3, None)
        assert {run.trajectory_status for run in await world.runs()} == {"unavailable"}
        assert await world.cursor(world.harness_agent.id) == world.harness.runs["r1"]["created_at"]
    world.add_run("r4", minutes_ago=5)
    arrived = await world.harness_pass()
    assert (arrived.stored, arrived.failed, arrived.stopped) == (1, 3, None)
    runs = {run.harness_run_id: run.trajectory_status for run in await world.runs()}
    assert runs == {"r1": "invalid", "r2": "invalid", "r3": "invalid", "r4": "valid"}


async def test_an_outage_that_lasts_two_passes_gives_up_no_harness_run(app_run_world):
    world = app_run_world
    blob = FlakyBlobStore()
    blob.refuse = {"r"}
    world.deps = dataclasses.replace(world.deps, blob_store=blob)
    for index, minutes in enumerate((40, 30, 20, 10), start=1):
        world.add_run(f"r{index}", minutes_ago=minutes)
    first = await world.harness_pass()
    assert (first.stored, first.failed, first.stopped) == (0, 3, app_runs.TOO_MANY_FAILURES)
    second = await world.harness_pass()
    assert (second.stored, second.failed) == (0, 4)
    assert {run.trajectory_status for run in await world.runs()} == {"unavailable"}
    assert await world.cursor(world.harness_agent.id) == world.harness.runs["r1"]["created_at"]
    blob.refuse = set()
    third = await world.harness_pass()
    assert (third.stored, third.failed, third.stopped) == (4, 0, None)
    assert {run.trajectory_status for run in await world.runs()} == {"valid"}


async def test_a_backlog_larger_than_one_listing_is_stored_oldest_first_with_none_lost(
    app_run_world, session_factory, monkeypatch
):
    world = app_run_world
    monkeypatch.setattr(pull, "MAX_HARNESS_SCAN", 2)
    monkeypatch.setattr(app_runs, "MAX_HARNESS_SCAN", 2)
    world.harness.page_cap = 1
    world.harness_agent = await AgentStore(session_factory, "default").edit(
        world.harness_agent.ref,
        settings=world.harness_agent.settings.model_copy(update={"app_runs_per_pass": 3}),
    )
    await world.deps.store.move_cursor(
        world.harness_agent.id, datetime.now(UTC) - timedelta(days=3)
    )
    ages = (4000, 3990, 3980, 3970, 1500, 30, 20, 10)
    for index, minutes in enumerate(ages):
        world.add_run(f"r{index}", minutes_ago=minutes)
    assert (await world.harness_pass()).stored == 3
    assert app_run_ids(await world.runs()) == ["r0", "r1", "r2"]
    assert (await world.harness_pass()).stored == 3
    assert (await world.harness_pass()).stored == 2
    assert app_run_ids(await world.runs()) == [f"r{index}" for index in range(len(ages))]
    assert (await world.harness_pass()).stored == 0


async def test_more_runs_in_one_minute_than_a_listing_holds_stop_the_pass(
    app_run_world, monkeypatch
):
    world = app_run_world
    monkeypatch.setattr(pull, "MAX_HARNESS_SCAN", 2)
    monkeypatch.setattr(app_runs, "MAX_HARNESS_SCAN", 2)
    world.harness.page_cap = 1
    created = datetime.now(UTC) - timedelta(minutes=10)
    for index in range(4):
        world.add_run(f"r{index}", minutes_ago=0, created_at=created + timedelta(seconds=index))
    result = await world.harness_pass()
    assert (result.stored, result.stopped) == (0, app_runs.TOO_MANY_RUNS)
    assert await world.cursor(world.harness_agent.id) <= created


async def test_a_harness_that_ignores_until_stops_a_capped_pass_with_the_reason(
    app_run_world, monkeypatch
):
    world = app_run_world
    world.harness.ignore_time_filter = True
    monkeypatch.setattr(pull, "MAX_HARNESS_SCAN", 1)
    monkeypatch.setattr(pull, "HARNESS_PAGE", 1)
    await world.deps.store.move_cursor(
        world.harness_agent.id, datetime.now(UTC) - timedelta(days=1)
    )
    world.add_run("r1", minutes_ago=23 * 60)
    world.add_run("r2", minutes_ago=10)
    world.add_run("r3", minutes_ago=5)
    start = await world.cursor(world.harness_agent.id)
    result = await world.harness_pass()
    assert (result.stored, result.stopped) == (0, app_runs.IGNORES_UNTIL)
    assert await world.cursor(world.harness_agent.id) == start
    assert await world.runs() == []


async def test_an_older_run_of_a_session_listed_again_leaves_the_newer_stored_run(app_run_world):
    world = app_run_world
    world.add_run("r0", minutes_ago=11 * 60, status="running")
    world.add_run("m1", minutes_ago=10 * 60, session_id="chat-9")
    world.add_run("m2", minutes_ago=5, session_id="chat-9")
    assert (await world.harness_pass()).stored == 2
    held = await world.cursor(world.harness_agent.id)
    assert held == world.harness.runs["r0"]["created_at"]
    polls = world.harness.runs["m1"]["polls"]
    again = await world.harness_pass()
    assert (again.stored, again.waiting) == (0, 1)
    [stored] = await world.runs()
    assert (stored.harness_run_id, stored.session_id) == ("m2", "chat-9")
    assert stored.trajectory_key == trajectory_key(stored.agent_id, "m2")
    assert await world.deps.blob_store.object_exists(stored.trajectory_key)
    assert world.harness.runs["m1"]["polls"] == polls
    older = AgentRunRecord(
        harness_run_id="m1",
        status=RunStatus.COMPLETED,
        started_at=world.harness.runs["m1"]["created_at"],
        session_id="chat-9",
    )
    saved = await world.deps.store.save(world.harness_agent.id, older, [])
    assert (saved.stored, saved.older_than_stored) == (False, True)
    assert [run.harness_run_id for run in await world.runs()] == ["m2"]


async def test_one_failure_storing_a_run_the_harness_answered_404_for_does_not_give_it_up(
    app_run_world,
):
    world = app_run_world
    blob = FlakyBlobStore()
    world.deps = dataclasses.replace(world.deps, blob_store=blob)
    world.add_run("r1", minutes_ago=30, no_trajectory=True)
    await world.harness_pass()
    [missing] = await world.runs()
    assert missing.trajectory_status == "unavailable" and "404" in missing.trajectory_note
    del world.harness.runs["r1"]["no_trajectory"]
    blob.refuse = {"r1"}
    failed = await world.harness_pass()
    assert (failed.stored, failed.failed) == (0, 1)
    [unstored] = await world.runs()
    assert unstored.trajectory_status == "unavailable"
    assert unstored.trajectory_note.startswith("evalkit could not store this run: OSError")
    blob.refuse = set()
    assert (await world.harness_pass()).stored == 1
    [repaired] = await world.runs()
    assert (repaired.id, repaired.trajectory_status) == (missing.id, "valid")


async def test_a_stored_run_keeps_the_harness_owner_and_session_start(app_run_world):
    world = app_run_world
    world.add_run(
        "m2",
        minutes_ago=30,
        session_id="chat-9",
        user_id="u-1",
        org_id="org-a",
        session_started_at=datetime.now(UTC) - timedelta(hours=20),
    )
    await world.harness_pass()
    [run] = await world.runs()
    listed = world.harness.runs["m2"]
    assert (run.user_id, run.org_id) == ("u-1", "org-a")
    assert (run.started_at, run.session_started_at) == (
        listed["created_at"],
        listed["session_started_at"],
    )


async def test_going_back_over_stored_chats_updates_them_in_place(app_run_world):
    world = app_run_world
    world.add_run("a1", minutes_ago=20 * 60, session_id="a")
    world.add_run("b1", minutes_ago=19 * 60, session_id="b")
    await world.harness_pass()
    before = await world.runs()
    world.add_run("b2", minutes_ago=18 * 60, session_id="b")
    start = world.harness.runs["a1"]["created_at"] - timedelta(hours=1)
    await world.deps.store.move_cursor(world.harness_agent.id, start)
    assert (await world.harness_pass()).stored == 1
    assert [(r.id, r.harness_run_id) for r in await world.runs()] == [
        (before[0].id, "a1"),
        (before[1].id, "b2"),
    ]


async def test_going_back_over_a_run_stored_without_its_owner_fills_it_in(app_run_world):
    world = app_run_world
    started = datetime.now(UTC) - timedelta(hours=20)
    owner = {"user_id": "u-1", "org_id": "org-a", "session_started_at": started}
    world.add_run("m2", minutes_ago=30, session_id="chat-9", **owner)
    await world.harness_pass()
    async with world.factory() as s:
        await s.execute(
            update(AgentRun).values(
                user_id=None,
                org_id=None,
                session_started_at=None,
                started_at=started,
                updated_at=AgentRun.updated_at,
            )
        )
        await s.commit()
    [before] = await world.runs()
    await world.deps.store.move_cursor(world.harness_agent.id, started - timedelta(hours=1))
    assert (await world.harness_pass()).stored == 0
    [after] = await world.runs()
    assert {name: getattr(after, name) for name in owner} == owner
    assert after.started_at == world.harness.runs["m2"]["created_at"]
    assert (after.id, after.updated_at) == (before.id, before.updated_at)


async def test_a_very_long_owner_id_does_not_stop_the_pass(app_run_world):
    world = app_run_world
    world.add_run("r1", minutes_ago=30, user_id="u" * 300, org_id="o" * 300)
    world.add_run("r2", minutes_ago=20)
    assert (await world.harness_pass()).stored == 2
    assert [len(run.user_id) for run in await world.runs()] == [300, 5]


async def test_a_pass_updates_no_run_that_misses_nothing(app_run_world):
    world = app_run_world
    world.add_run("stuck", minutes_ago=60, status="running")
    world.add_run("r1", minutes_ago=30)
    world.add_run("r2", minutes_ago=20, user_id="u-1", org_id=None)
    await world.harness_pass()
    updates: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE agent_runs"):
            updates.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        assert (await world.harness_pass()).waiting == 1
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert updates == []


async def record_eval(
    world, harness_run_id: str, session_id: str | None, agent_id: int | None = None
) -> None:
    async with world.factory() as s:
        await insert_agent_run(
            s,
            agent_id or world.harness_agent.id,
            AgentRunRecord(
                harness_run_id=harness_run_id,
                session_id=session_id,
                status=RunStatus.COMPLETED,
                started_at=datetime.now(UTC),
            ),
            RunKind.EVAL,
        )
        await s.commit()


async def test_earlier_runs_of_an_eval_session_are_not_stored_as_app_runs(app_run_world):
    world = app_run_world
    world.add_run("t1", minutes_ago=12, session_id="conv-1")
    world.add_run("t2", minutes_ago=10, session_id="conv-1")
    await record_eval(world, "t2", "conv-1")
    result = await world.harness_pass()
    assert result.stored == 0
    assert [run.kind for run in await world.runs()] == ["eval"]


async def test_runs_of_an_eval_session_are_skipped_when_its_recorded_run_is_not_listed(
    app_run_world,
):
    world = app_run_world
    world.add_run("t1", minutes_ago=12, session_id="conv-1")
    world.add_run("a1", minutes_ago=11, session_id="chat-2")
    await record_eval(world, "t9", "conv-1")
    result = await world.harness_pass()
    assert result.stored == 1
    assert app_run_ids(await world.runs()) == ["a1"]


async def test_an_eval_run_takes_over_the_app_rows_of_its_session(app_run_world):
    world = app_run_world
    world.add_run("t1", minutes_ago=12, session_id="conv-1")
    world.add_run("a1", minutes_ago=11, session_id="chat-2")
    assert (await world.harness_pass()).stored == 2
    [taken] = [run for run in await world.runs() if run.harness_run_id == "t1"]
    assert await world.gauges(taken.id)
    await record_eval(world, "t2", "conv-1")
    runs = await world.runs()
    assert sorted((run.harness_run_id, run.kind) for run in runs) == [
        ("a1", "app"),
        ("t2", "eval"),
    ]
    assert await world.gauges(taken.id) == {}
    world.add_run("t2", minutes_ago=10, session_id="conv-1")
    assert (await world.harness_pass()).stored == 0


async def test_an_eval_run_leaves_app_rows_alone_without_a_shared_session(app_run_world):
    world = app_run_world
    world.add_run("t1", minutes_ago=12, session_id="conv-1")
    assert (await world.harness_pass()).stored == 1
    await record_eval(world, "x1", None)
    await record_eval(world, "x2", "conv-1", agent_id=world.agent.id)
    assert app_run_ids(await world.runs()) == ["t1"]


async def test_a_refused_eval_insert_leaves_the_app_rows_of_its_session(app_run_world):
    world = app_run_world
    await record_eval(world, "t2", "conv-1")
    async with world.factory() as s:
        await insert_agent_run(
            s,
            world.harness_agent.id,
            AgentRunRecord(
                harness_run_id="t1",
                session_id="conv-1",
                status=RunStatus.COMPLETED,
                started_at=datetime.now(UTC),
            ),
            RunKind.APP,
        )
        await s.commit()
    await record_eval(world, "t2", "conv-1")
    assert app_run_ids(await world.runs()) == ["t1"]
