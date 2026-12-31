import json
from types import SimpleNamespace

import pytest

from evalkit.config import CostMapConfig
from evalkit.contracts.cases import Case, ConversationEvaluators, SimulatorFidelity
from evalkit.contracts.enums import ExperimentStatus
from evalkit.contracts.settings import JudgeSettings, SimulatorSettings
from evalkit.core.blob import tenant_prefix
from evalkit.core.conversation import simulated, stop_judge
from evalkit.core.evaluators import conversation_fidelity
from evalkit.core.judge import JudgeFailed, JudgeUsage
from evalkit.core.runner import ExperimentRequest, NoJudge, resolve_simulator
from evalkit.store.base import Selection
from tests.fake_harness import FakeHarness, pause
from tests.native import approve, seed_env, simulated_case, start, sync_cases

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
    conversation = detail.conversation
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
    assert detail.conversation["turns"] == 1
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
    assert detail.conversation["turns"] == 2
    assert detail.conversation["ended_by"] == "error"


def play_user(monkeypatch, *replies):
    calls = []

    async def fake(*args, **kwargs):
        calls.append(kwargs)
        kwargs["usage"].input_tokens += 100
        kwargs["usage"].output_tokens += 10
        reply = replies[len(calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply, kwargs["usage"]

    monkeypatch.setattr(simulated, "call_judge", fake)
    monkeypatch.setattr(stop_judge, "call_judge", keep_going)
    return calls


async def keep_going(*args, **kwargs):
    kwargs["usage"].input_tokens += 50
    return stop_judge.TurnCheck(reason="not yet", goal_met=False, stuck=False), kwargs["usage"]


async def simulate(env, case):
    await sync_cases(env, [case])
    await approve(env, case_ids=[case.id])
    return await start(
        env,
        ExperimentRequest(
            dataset="finance@canonical",
            agent="fake@canonical",
            selection=Selection(case_ids=[case.id]),
        ),
    )


async def test_simulated_case_records_the_simulator(
    tmp_path, stub_judges, session_factory, monkeypatch
):
    calls = play_user(
        monkeypatch,
        simulated.SimulatedReply(message="Order 123, please refund it.", stop=None, revealed=[]),
        simulated.SimulatedReply(message="", stop="done", reason="refund offered", revealed=[]),
    )
    env = await seed_env(session_factory, tmp_path, FakeHarness(conversation="stateless"))
    exp = await simulate(env, simulated_case())

    assert (await env.experiment(exp.id)).status is ExperimentStatus.COMPLETED
    [detail] = await env.details(exp.id)
    run = detail.agent_run
    assert run.status == "completed"
    conversation = detail.conversation
    assert conversation["ended_by"] == "user_done"
    assert conversation["turns"] == 2
    simulator = conversation["simulator"]
    assert simulator["model"] == "judge-model"
    assert simulator["calls"] == 2
    assert simulator["retries"] == 0
    assert simulator["input_tokens"] == 200
    assert simulator["cost_usd"] == pytest.approx(200 * 1e-6 + 20 * 2e-6)
    assert conversation["stop_judge"]["calls"] == 2
    assert {c["model"] for c in calls} == {"judge-model"}
    assert {c["tag"] for c in calls} == {"eval-simulated-user"}
    assert run.session_id is not None
    assert [c["session_id"] for c in calls] == [run.session_id, run.session_id]


async def test_an_agent_that_cannot_pause_gets_the_same_requests(
    tmp_path, stub_judges, session_factory, monkeypatch
):
    calls = play_user(
        monkeypatch,
        simulated.SimulatedReply(message="Order 123, please refund it.", stop=None, revealed=[]),
        simulated.SimulatedReply(message="", stop="done", reason="refund offered", revealed=[]),
    )
    fake = FakeHarness(conversation="stateless")
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await simulate(env, simulated_case())

    def body(turn, conversation):
        metadata = {"experiment_id": str(exp.id), "case_id": "sim-1", "repetition": 1, "turn": turn}
        question = {"question": "I want a refund."}
        return {"input": question, "metadata": metadata, "conversation": conversation}

    said = [
        {"role": "user", "content": "I want a refund."},
        {"role": "assistant", "content": "reply 1: I want a refund."},
        {"role": "user", "content": "Order 123, please refund it."},
    ]
    assert fake.received_payloads == {
        "sess-1": body(1, {"messages": said[:1]}),
        "sess-2": body(2, {"session_id": "conv-1", "messages": said}),
    }
    [detail] = await env.details(exp.id)
    assert (detail.agent_run.status, detail.agent_run.answer) == (
        "completed",
        "reply 2: Order 123, please refund it.",
    )
    assert "pauses" not in detail.conversation
    assert {c["system_prompt"] for c in calls} == {simulated.SYSTEM_PROMPT}


async def test_a_run_that_pauses_twice_stores_both_answers(
    tmp_path, stub_judges, session_factory, monkeypatch
):
    def pick(choice):
        reply = simulated.QuestionReply(question=1, choices=[choice], text=None, revealed=[])
        return simulated.SimulatedAnswer(reason="r", answers=[reply])

    play_user(
        monkeypatch,
        pick(2),
        pick(1),
        simulated.SimulatedReply(message="", stop="done", reason="refunded", revealed=[]),
    )
    fake = FakeHarness(
        conversation="stateless", pauses=[pause("p1", "EU", "US"), pause("p2", "Approve", "No")]
    )
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await simulate(env, simulated_case())

    [detail] = await env.details(exp.id)
    assert (detail.agent_run.status, detail.agent_run.harness_run_id) == ("completed", "sess-1")
    assert list(fake.runs) == ["sess-1"]
    conversation = detail.conversation
    assert (conversation["turns"], conversation["ended_by"]) == (1, "user_done")
    assert [p["answers"][0]["selected"] for p in conversation["pauses"]] == [["US"], ["Approve"]]


async def test_a_single_turn_run_that_pauses_fails_with_a_clear_message(
    tmp_path, stub_judges, session_factory
):
    fake = FakeHarness(pauses=[pause("p1", "EU")], pause_unasked=True)
    env = await seed_env(session_factory, tmp_path, fake)
    case = Case.model_validate({"id": "single", "input": {"question": "Refund?"}})
    exp = await simulate(env, case)

    [detail] = await env.details(exp.id)
    assert detail.agent_run.status == "failed"
    assert "nobody can answer" in detail.agent_run.error
    assert fake.stop_calls == [detail.agent_run.harness_run_id]


async def test_simulator_fidelity_flags_a_broken_simulated_user(
    tmp_path, stub_judges, session_factory, monkeypatch
):
    play_user(
        monkeypatch,
        simulated.SimulatedReply(message="As a test user, refund me.", stop=None, revealed=[]),
        simulated.SimulatedReply(message="", stop="done", reason="refund offered", revealed=[]),
    )

    async def fidelity_judge(cfg, **kwargs):
        checks = [
            conversation_fidelity.FidelityCheck(
                check=check, held=check != "goal_leak", turn=2 if check == "goal_leak" else None
            )
            for check in (*conversation_fidelity.MESSAGE_CHECKS, conversation_fidelity.FINISH)
        ]
        return conversation_fidelity.FidelityOutput(checks=checks), JudgeUsage()

    monkeypatch.setattr(conversation_fidelity, "call_judge", fidelity_judge)
    env = await seed_env(session_factory, tmp_path, FakeHarness(conversation="stateless"))
    case = simulated_case()
    fidelity = ConversationEvaluators(simulator_fidelity=SimulatorFidelity())
    evaluators = case.evaluators.model_copy(update={"conversation": fidelity})
    exp = await simulate(env, case.model_copy(update={"evaluators": evaluators}))

    [detail] = await env.details(exp.id)
    [row] = [e for e in detail.evaluations if e.name == "simulator_fidelity"]
    assert (row.value, row.label, row.error) == (pytest.approx(5 / 6), "flag", None)


async def test_simulator_failure_invalidates_the_run_with_its_reason(
    tmp_path, stub_judges, session_factory, monkeypatch
):
    play_user(monkeypatch, JudgeFailed("the judge's openai endpoint answered 500: down"))
    env = await seed_env(session_factory, tmp_path, FakeHarness(conversation="stateless"))
    exp = await simulate(env, simulated_case(mode="hybrid"))

    [detail] = await env.details(exp.id)
    run = detail.agent_run
    assert run.status == "cancelled"
    assert run.error is None
    assert detail.evaluations == []
    assert detail.invalid_reason == (
        "simulated user failed: the judge's openai endpoint answered 500: down"
    )
    conversation = detail.conversation
    assert conversation["ended_by"] == "simulator_error"
    assert conversation["turns"] == 2
    assert conversation["simulator"]["calls"] == 1
    assert conversation["stop_judge"]["calls"] == 2


async def test_a_stuck_agent_ends_the_run_with_the_stop_judges_reason(
    tmp_path, stub_judges, session_factory, monkeypatch
):
    calls = []

    async def fake(*args, **kwargs):
        calls.append(kwargs)
        kwargs["usage"].input_tokens += 100
        stuck = len(calls) == 2
        return stop_judge.TurnCheck(
            reason="it lost the order", goal_met=False, stuck=stuck
        ), kwargs["usage"]

    monkeypatch.setattr(stop_judge, "call_judge", fake)
    fake_harness = FakeHarness(conversation="stateless")
    env = await seed_env(session_factory, tmp_path, fake_harness)
    case = Case.model_validate(
        {
            "id": "stuck",
            "input": {"question": "Hi, order 1 arrived broken."},
            "conversation": {
                "user": {"mode": "scripted", "turns": ["It is 123.", "Hello?", "Thanks."]},
                "stop_on_stuck": True,
            },
        }
    )
    exp = await simulate(env, case)

    [detail] = await env.details(exp.id)
    run = detail.agent_run
    assert run.status == "completed"
    conversation = detail.conversation
    assert (conversation["ended_by"], conversation["turns"]) == ("agent_stuck", 2)
    assert conversation["reason"] == "it lost the order"
    assert conversation["simulator"] is None
    assert conversation["stop_judge"]["calls"] == 2
    assert {c["tag"] for c in calls} == {"eval-stop-judge"}
    assert [c["session_id"] for c in calls] == [run.session_id, run.session_id]


SIMULATED = SimpleNamespace(
    conversation={"user": {"mode": "simulated"}}, evaluators={}, effective_evaluators={}
)
SCRIPTED = SimpleNamespace(conversation={"user": {"mode": "scripted"}})


class ProviderCredentials:
    def provider_judge(self, name):
        assert name == "openai"
        return "http://llm.test/v1", "sk-stored", "openai"


def experiment(judge, simulator=None):
    return SimpleNamespace(config=SimpleNamespace(judge=judge, simulator=simulator))


def runner_deps(tmp_path):
    rates = tmp_path / "costs.json"
    rates.write_text(json.dumps({"m": {"input_cost_per_token": 1e-6}}))
    return SimpleNamespace(
        cfg=SimpleNamespace(cost_map=CostMapConfig(source=str(rates))),
        judge_api_key="sk-own",
        credentials=ProviderCredentials(),
        extension_evaluators={},
    )


def test_resolve_simulator_is_none_without_a_simulated_case(tmp_path):
    assert resolve_simulator(runner_deps(tmp_path), experiment(None), [SCRIPTED]) is None


def test_resolve_simulator_sets_up_the_judge_for_a_stop_checked_case(tmp_path):
    judge = JudgeSettings(base_url="http://judge.test/v1", model="m")
    stop_checked = SimpleNamespace(
        conversation={"user": {"mode": "scripted"}, "expect": {2: "Finds the order"}},
        evaluators={},
        effective_evaluators={},
    )
    setup = resolve_simulator(runner_deps(tmp_path), experiment(judge), [stop_checked])
    assert setup is not None and setup.judge == judge


def test_resolve_simulator_needs_a_judge(tmp_path):
    with pytest.raises(NoJudge):
        resolve_simulator(runner_deps(tmp_path), experiment(None), [SIMULATED])


def test_resolve_simulator_brings_the_runs_own_key_to_a_base_url_judge(tmp_path):
    judge = JudgeSettings(base_url="http://judge.test/v1", model="m")
    settings = SimulatorSettings(model="small", temperature=0.2)
    setup = resolve_simulator(runner_deps(tmp_path), experiment(judge, settings), [SIMULATED])
    assert setup is not None
    assert (setup.judge, setup.api_key, setup.settings) == (judge, "sk-own", settings)
    assert setup.cost_map == {"m": {"input_cost_per_token": 1e-6}}


def test_resolve_simulator_reads_a_provider_judges_stored_key(tmp_path):
    judge = JudgeSettings(provider="openai", model="m")
    setup = resolve_simulator(runner_deps(tmp_path), experiment(judge), [SIMULATED])
    assert setup is not None
    assert setup.api_key == "sk-stored"
    assert setup.judge.provider is None
    assert (setup.judge.base_url, setup.judge.api_type, setup.judge.model) == (
        "http://llm.test/v1",
        "openai",
        "m",
    )


CLEANUP = {"accepts": {"cleanup": True}}


async def test_cleanup_is_the_last_request_of_a_conversation(
    tmp_path, stub_judges, session_factory
):
    fake = FakeHarness(
        conversation="stateless",
        workspace_files={"outputs/report.md": b"# r"},
        capabilities_overrides=CLEANUP,
    )
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await converse(env, "chat-1")

    assert exp.status is ExperimentStatus.COMPLETED
    assert fake.cleanup_calls == ["sess-3"]
    assert fake.requests[-1] == "POST /evalkit/v1/runs/sess-3/cleanup"


async def test_a_reused_session_is_never_cleaned_up(tmp_path, stub_judges, session_factory):
    fake = FakeHarness(
        conversation="stateless",
        session_id_on_turn=dict.fromkeys((1, 2, 3), "same"),
        capabilities_overrides=CLEANUP,
    )
    env = await seed_env(session_factory, tmp_path, fake)
    exp = await converse(env, "chat-1", repetitions=2)

    runs = [d.agent_run for d in await env.details(exp.id)]
    kept = [r.harness_run_id for r in runs if "#reused-" not in r.harness_run_id]
    assert len(kept) == 1
    assert fake.cleanup_calls == kept
