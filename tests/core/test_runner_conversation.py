import json

from evalkit.contracts.cases import Case
from evalkit.contracts.enums import ExperimentStatus
from evalkit.core.blob import tenant_prefix
from evalkit.core.runner import ExperimentRequest
from evalkit.store.base import Selection
from tests.fake_harness import FakeHarness
from tests.native import approve, seed_env, start, sync_cases

CHATS = [
    Case.model_validate(
        {
            "id": f"chat-{n}",
            "input": {"question": f"Hi, order {n} arrived broken."},
            "conversation": {"user": {"mode": "scripted", "turns": ["It is 123.", "Thanks."]}},
        }
    )
    for n in (1, 2)
]


async def converse(env, *case_ids: str, repetitions: int = 1):
    await sync_cases(env, CHATS)
    await approve(env, case_ids=[c.id for c in CHATS])
    return await start(
        env,
        ExperimentRequest(
            dataset="finance@canonical",
            agent="fake@canonical",
            selection=Selection(case_ids=list(case_ids)),
            repetitions=repetitions,
        ),
    )


async def test_harness_conversation_records_one_eval_run_per_case(
    tmp_path, stub_judges, session_factory
):
    fake = FakeHarness(conversation="stateless")
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await converse(env, "chat-1")

    assert (await env.experiment(exp.id)).status is ExperimentStatus.COMPLETED
    [detail] = await env.details(exp.id)
    run = detail.agent_run
    assert run.status == "completed"
    assert fake.sessions == {"conv-1": ["sess-1", "sess-2", "sess-3"]}
    assert run.harness_run_id == "sess-3"
    assert run.session_id == "conv-1"
    assert run.answer == "reply 3: Thanks."
    conversation = run.metrics["conversation"]
    assert conversation["turns"] == 3
    assert conversation["ended_by"] == "script_end"
    assert conversation["turn_run_ids"] == ["sess-1", "sess-2", "sess-3"]
    assert conversation["session_id"] == "conv-1"
    assert run.trajectory_status == "valid"
    stored = json.loads(env.blob.objects[f"{tenant_prefix('default')}{run.trajectory_key}"])
    users = [s["message"] for s in stored["steps"] if s["source"] == "user"]
    assert users == ["Hi, order 1 arrived broken.", "It is 123.", "Thanks."]


async def test_turn_metadata_names_the_case_and_the_turn(tmp_path, stub_judges, session_factory):
    fake = FakeHarness(conversation="stateful")
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await converse(env, "chat-1")

    metadata = [fake.received_payloads[f"sess-{n}"]["metadata"] for n in (1, 2, 3)]
    assert [m["turn"] for m in metadata] == [1, 2, 3]
    assert {(m["experiment_id"], m["case_id"]) for m in metadata} == {(str(exp.id), "chat-1")}
    [detail] = await env.details(exp.id)
    assert detail.agent_run.trajectory_status == "valid"


async def test_workspace_and_artifacts_come_from_the_last_turn(
    tmp_path, stub_judges, session_factory
):
    fake = FakeHarness(conversation="stateless", workspace_files={"outputs/report.md": b"# r"})
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await converse(env, "chat-1")

    prefix = tenant_prefix("default")
    artifacts = [k for k in env.blob.objects if k.startswith(f"{prefix}artifacts/")]
    workspaces = [k for k in env.blob.objects if k.startswith(f"{prefix}workspaces/")]
    assert artifacts == [f"{prefix}artifacts/{exp.agent_id}/sess-3/outputs/report.md"]
    assert workspaces == [f"{prefix}workspaces/{exp.agent_id}/sess-3.json"]


async def test_a_turn_without_a_session_fails_the_conversation(
    tmp_path, stub_judges, session_factory
):
    fake = FakeHarness(conversation="stateless", omit_session_id=True)
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await converse(env, "chat-1")

    [detail] = await env.details(exp.id)
    run = detail.agent_run
    assert run.status == "failed"
    assert run.harness_run_id == "sess-1"
    assert run.session_id is None
    assert run.error == "turn 1: harness protocol violation: turn 1 returned no session_id"
    assert run.metrics["conversation"]["turns"] == 1
    assert fake.stop_calls == ["sess-1"]


async def test_a_session_id_reused_by_another_conversation_fails_that_run(
    tmp_path, stub_judges, session_factory
):
    fake = FakeHarness(conversation="stateless")
    env = await seed_env(session_factory, tmp_path, fake)
    first = await converse(env, "chat-1")
    fake.sessions.clear()
    second = await start(
        env,
        ExperimentRequest(
            dataset="finance@canonical",
            agent="fake@canonical",
            selection=Selection(case_ids=["chat-1"]),
        ),
    )

    [kept] = await env.details(first.id)
    assert kept.agent_run.session_id == "conv-1"
    [reused] = await env.details(second.id)
    assert reused.agent_run.status == "failed"
    assert reused.agent_run.error.startswith("run or session id conv-1 was already used")
    assert reused.agent_run.session_id is None
    assert "#reused-" in reused.agent_run.harness_run_id


async def test_two_conversations_of_one_experiment_cannot_share_a_session(
    tmp_path, stub_judges, session_factory
):
    fake = FakeHarness(conversation="stateless", session_id_on_turn={1: "same"})
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await converse(env, "chat-1", repetitions=2)

    runs = sorted((d.agent_run for d in await env.details(exp.id)), key=lambda r: r.status)
    assert [r.status for r in runs] == ["completed", "failed"]
    assert runs[0].session_id == "same"
    assert runs[1].error == (
        f"session id same was already used in experiment {exp.id}; "
        "each conversation needs its own session"
    )


async def test_conversation_holds_one_concurrency_slot(tmp_path, stub_judges, session_factory):
    fake = FakeHarness(
        conversation="stateless", capabilities_overrides={"limits": {"max_concurrent_runs": 1}}
    )
    env = await seed_env(session_factory, tmp_path, fake)
    await converse(env, "chat-1", "chat-2")

    assert sorted(fake.sessions.values()) == [
        ["sess-1", "sess-2", "sess-3"],
        ["sess-4", "sess-5", "sess-6"],
    ]


async def test_a_failed_turn_ends_the_conversation_on_that_run(
    tmp_path, stub_judges, session_factory
):
    fake = FakeHarness(conversation="stateless", fail_on_turn=2)
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await converse(env, "chat-1")

    [detail] = await env.details(exp.id)
    run = detail.agent_run
    assert fake.sessions == {"conv-1": ["sess-1", "sess-2"]}
    assert (run.status, run.harness_run_id, run.session_id) == ("failed", "sess-2", "conv-1")
    assert run.metrics["conversation"]["turns"] == 2
    assert run.metrics["conversation"]["ended_by"] == "error"
