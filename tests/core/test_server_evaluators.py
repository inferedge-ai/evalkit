from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from evalkit.contracts.cases import Case
from evalkit.contracts.enums import ExperimentStatus, ScoredOn
from evalkit.contracts.harness import Capabilities
from evalkit.contracts.settings import JudgeSettings, SimulatorSettings
from evalkit.core.agents import explicit
from evalkit.core.evaluators.base import BUILTIN_EVALUATORS
from evalkit.core.evaluators.rubrics import ANSWER_RUBRIC_EMITS
from evalkit.core.judge import JudgeUsage
from evalkit.core.runner import (
    ExperimentRequest,
    MissingJudgeKey,
    NeedsOwnConversationJudge,
    NoJudge,
    evaluate_experiment,
    harness_capabilities,
    judge_key_for,
    prepare_experiment,
)
from evalkit.core.server_evaluators import (
    ExtensionEvaluatorInfo,
    Location,
    ServerScore,
    judges_conversations,
    resolve_location,
)
from evalkit.core.workspace import parse_slug
from evalkit.store.base import ScoreRow
from tests.fake_agents import JUDGE_URL
from tests.native import HOLDER, seed_env, simulated_case, start, suite_case, sync_cases

PROVIDER = JudgeSettings(provider="judge", model="judge-model")
BYOK = JudgeSettings(base_url=JUDGE_URL, model="judge-model")
RUN = ExperimentRequest(dataset="finance@canonical", agent="fake@canonical")


class FakeServer:
    def __init__(self, fail: bool = False):
        self.calls: list[tuple[int, str, dict]] = []
        self.fail = fail

    async def score(self, experiment_run_id: int, name: str, config: dict[str, Any]) -> ServerScore:
        self.calls.append((experiment_run_id, name, config))
        if self.fail:
            raise ConnectionError("server down")
        return ServerScore(
            rows=[ScoreRow(name=emit, score=0.9, label="pass") for emit in ANSWER_RUBRIC_EMITS],
            judge_usage=JudgeUsage(input_tokens=1000, output_tokens=100),
        )

    async def extension_evaluators(self) -> dict[str, ExtensionEvaluatorInfo]:
        return {}


@pytest.mark.parametrize(
    ("name", "judge", "where"),
    [
        ("answer_rubrics", PROVIDER, Location.SERVER),
        ("answer_rubrics", BYOK, Location.LOCAL),
        ("presentation_judge", PROVIDER, Location.SERVER),
        ("presentation_judge", BYOK, Location.LOCAL),
        ("trajectory_rubrics", PROVIDER, Location.SERVER),
        ("trajectory_rubrics", BYOK, Location.LOCAL),
        ("tool_trajectory_match", PROVIDER, Location.LOCAL),
        ("required_tools_called", PROVIDER, Location.LOCAL),
        ("max_response_time", PROVIDER, Location.LOCAL),
        ("max_response_time", BYOK, Location.LOCAL),
    ],
)
def test_resolve_location(name, judge, where):
    assert resolve_location(BUILTIN_EVALUATORS[name], judge) is where


async def _scored(env, server: FakeServer, judge: JudgeSettings):
    env.deps.server_evaluators = server
    exp = await start(env, RUN.model_copy(update={"judge": judge}))
    assert exp.status is ExperimentStatus.COMPLETED, exp.status_error
    return exp, {e.name: e for e in (await env.details(exp.id))[0].evaluations}


async def test_provider_judge_scores_judge_builtins_through_the_server(
    tmp_path, stub_judges, session_factory
):
    env = await seed_env(session_factory, tmp_path)
    server = FakeServer()
    exp, rows = await _scored(env, server, PROVIDER)
    assert {name for _, name, _ in server.calls} == {"answer_rubrics"}
    assert server.calls[0][2]["rubrics"][0]["rubric"] == "States revenue of $1.2B."
    assert rows["answer_rubric_score"].value == 0.9
    assert rows["answer_rubric_score"].scored_on is ScoredOn.SERVER
    assert rows["max_response_time"].scored_on is ScoredOn.LOCAL
    assert rows["required_tool_calls"].scored_on is ScoredOn.LOCAL
    assert rows["gauge_judge_cost_usd"].value == pytest.approx(0.0012)

    server.calls.clear()
    await evaluate_experiment(env.deps, exp.id)
    assert server.calls == []


async def test_base_url_judge_never_calls_the_server(tmp_path, stub_judges, session_factory):
    env = await seed_env(session_factory, tmp_path)
    server = FakeServer()
    _, rows = await _scored(env, server, BYOK)
    assert server.calls == []
    assert rows["answer_rubric_score"].value == 0.5
    assert rows["answer_rubric_score"].scored_on is ScoredOn.LOCAL


async def test_a_failing_server_call_is_an_error_row_and_rescored_later(
    tmp_path, stub_judges, session_factory
):
    env = await seed_env(session_factory, tmp_path)
    server = FakeServer(fail=True)
    exp, rows = await _scored(env, server, PROVIDER)
    assert rows["answer_rubrics"].label == "error"
    assert "server down" in (rows["answer_rubrics"].error or "")
    assert rows["answer_rubrics"].scored_on is ScoredOn.SERVER
    assert rows["max_response_time"].error is None
    assert len(server.calls) == 2
    server.fail = False
    await evaluate_experiment(env.deps, exp.id)
    assert len(server.calls) == 4
    rows = {e.name: e for e in (await env.details(exp.id))[0].evaluations}
    assert rows["answer_rubric_score"].value == 0.9


async def test_server_runs_stamp_every_row_server(tmp_path, stub_judges, session_factory):
    env = await seed_env(session_factory, tmp_path)
    env.deps.scored_on = ScoredOn.SERVER
    exp = await start(env, RUN.model_copy(update={"judge": BYOK}))
    assert {e.scored_on for e in (await env.details(exp.id))[0].evaluations} == {ScoredOn.SERVER}


async def test_no_judge_is_refused_only_when_a_case_needs_one(
    tmp_path, stub_judges, session_factory
):
    env = await seed_env(session_factory, tmp_path)
    agent = await env.deps.agents.get(explicit(parse_slug("fake@canonical")))
    caps = await harness_capabilities(
        agent, env.deps.credentials.key_for("agent", agent.ref), env.deps.harness_transport
    )

    async def prepare_without_judge(dataset: str):
        return await prepare_experiment(
            env.store,
            ExperimentRequest(dataset=dataset, agent="fake@canonical"),
            agent=agent,
            caps=caps,
            remote_evaluators={},
            judge=None,
            runner="admin",
            holder=HOLDER,
        )

    with pytest.raises(NoJudge):
        await prepare_without_judge("finance@canonical")
    await sync_cases(
        env,
        [
            suite_case(
                "plain-1", "q1", evaluators={"output": {"max_response_time": {"max_seconds": 600}}}
            )
        ],
        dataset="plain",
    )
    exp, _ = await prepare_without_judge("plain@canonical")
    assert exp.config.judge is None


CHAT_CAPS = Capabilities(
    agent="fake", accepts={"conversation": True}, provides={"trajectory": True}
)


async def prepare_simulated(
    env, judge, *, server_driven, simulator=None, cases=None, caps=CHAT_CAPS
):
    await sync_cases(env, cases or [simulated_case()], dataset="chat")
    agent = await env.deps.agents.get(explicit(parse_slug("fake@canonical")))
    return await prepare_experiment(
        env.store,
        ExperimentRequest(dataset="chat@canonical", agent="fake@canonical", simulator=simulator),
        agent=agent,
        caps=caps,
        remote_evaluators={},
        judge=judge,
        runner="admin",
        holder=HOLDER,
        server_driven=server_driven,
    )


@pytest.mark.parametrize("mode", ["simulated", "hybrid"])
async def test_prepare_refuses_provider_judge_for_local_simulated_cases(
    tmp_path, stub_judges, session_factory, mode
):
    env = await seed_env(session_factory, tmp_path)
    with pytest.raises(NeedsOwnConversationJudge, match="--judge-base-url"):
        await prepare_simulated(
            env, PROVIDER, server_driven=False, cases=[simulated_case(mode=mode)]
        )


async def test_prepare_drops_simulated_case_the_harness_cannot_hold(
    tmp_path, stub_judges, session_factory
):
    env = await seed_env(session_factory, tmp_path)
    plain = suite_case("plain-1", "What is 2+2?", evaluators={})
    exp, dropped = await prepare_simulated(
        env,
        PROVIDER,
        server_driven=False,
        cases=[simulated_case(), plain],
        caps=Capabilities(agent="fake"),
    )
    assert dropped.conversations == ("sim-1",)
    assert exp.config.judge == PROVIDER


async def test_prepare_needs_no_judge_for_a_scripted_case(tmp_path, stub_judges, session_factory):
    env = await seed_env(session_factory, tmp_path)
    scripted = Case.model_validate(
        {
            "id": "scripted-1",
            "input": {"question": "Hi"},
            "conversation": {"user": {"mode": "scripted", "turns": ["And then?"]}},
            "evaluators": {},
        }
    )
    exp, _ = await prepare_simulated(env, None, server_driven=False, cases=[scripted])
    assert exp.config.judge is None


def stop_checked_case(extra):
    return Case.model_validate(
        {
            "id": "stop-1",
            "input": {"question": "Hi"},
            "conversation": {
                "user": {"mode": "scripted", "turns": ["And then?", "Thanks"]},
                **extra,
            },
            "evaluators": {},
        }
    )


STOP_CHECKS = [{"stop_on_stuck": True}, {"expect": {1: "Greets the user"}}]


@pytest.mark.parametrize("extra", STOP_CHECKS)
async def test_prepare_refuses_provider_judge_for_local_stop_checked_cases(
    tmp_path, stub_judges, session_factory, extra
):
    env = await seed_env(session_factory, tmp_path)
    with pytest.raises(NeedsOwnConversationJudge, match="--judge-base-url"):
        await prepare_simulated(
            env, PROVIDER, server_driven=False, cases=[stop_checked_case(extra)]
        )


@pytest.mark.parametrize("extra", STOP_CHECKS)
async def test_prepare_needs_a_judge_for_stop_checked_cases(
    tmp_path, stub_judges, session_factory, extra
):
    env = await seed_env(session_factory, tmp_path)
    with pytest.raises(NoJudge):
        await prepare_simulated(env, None, server_driven=False, cases=[stop_checked_case(extra)])


async def test_prepare_allows_provider_judge_when_server_driven(
    tmp_path, stub_judges, session_factory
):
    env = await seed_env(session_factory, tmp_path)
    simulator = SimulatorSettings(model="user-model", temperature=0.7, seed=3)
    exp, _ = await prepare_simulated(env, PROVIDER, server_driven=True, simulator=simulator)
    assert exp.config.simulator == simulator
    assert (await env.experiment(exp.id)).config.simulator == simulator


async def test_prepare_allows_own_judge_for_local_simulated_cases(
    tmp_path, stub_judges, session_factory
):
    env = await seed_env(session_factory, tmp_path)
    exp, _ = await prepare_simulated(env, BYOK, server_driven=False)
    assert exp.config.simulator is None


async def test_simulated_case_needs_a_judge(tmp_path, stub_judges, session_factory):
    env = await seed_env(session_factory, tmp_path)
    with pytest.raises(NoJudge):
        await prepare_simulated(env, None, server_driven=True)


def test_judges_conversations_with_a_simulated_user_or_stop_checks():
    views = {
        mode: SimpleNamespace(conversation={"user": {"mode": mode}})
        for mode in ("scripted", "simulated", "hybrid")
    }
    assert not judges_conversations([views["scripted"], SimpleNamespace(conversation=None)])
    assert judges_conversations([views["scripted"], views["simulated"]])
    assert judges_conversations([views["hybrid"]])
    for extra in ({"stop_on_stuck": True}, {"expect": {2: "Finds the order"}}):
        case = SimpleNamespace(conversation={"user": {"mode": "scripted"}, **extra})
        assert judges_conversations([case])
    stopless = {"user": {"mode": "scripted"}, "stop_on_stuck": False, "expect": {}}
    assert not judges_conversations([SimpleNamespace(conversation=stopless)])


@pytest.mark.parametrize("plays_user", [True, False])
@pytest.mark.parametrize(
    "conversation",
    [
        {"user": {"mode": "simulated"}},
        {"user": {"mode": "scripted"}, "stop_on_stuck": True},
        {"user": {"mode": "scripted"}, "expect": {1: "Greets the user"}},
    ],
)
def test_judge_key_for_judged_conversations_only_when_playing_the_user(plays_user, conversation):
    cases = [SimpleNamespace(conversation=conversation, effective_evaluators={})]
    if plays_user:
        with pytest.raises(MissingJudgeKey, match=JUDGE_URL):
            judge_key_for(BYOK, None, cases, plays_user=True)
    else:
        assert judge_key_for(BYOK, None, cases) is None


@pytest.mark.parametrize(
    "body",
    [
        {"temperature": -0.1},
        {"temperature": 2.5},
        {"seed": -1},
        {"model": ""},
        {"model": "m", "top_p": 0.9},
        {"temperature": "0.5"},
    ],
)
def test_simulator_settings_reject(body):
    with pytest.raises(ValidationError):
        SimulatorSettings.model_validate(body)
