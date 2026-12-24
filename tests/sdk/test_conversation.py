import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from evalkit.contracts.harness import Accepts, Capabilities, Provides
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.capabilities import SDK_CONTRACT_VERSION, supports_conversation
from evalkit.core.conversation import simulated, stop_judge
from evalkit.core.conversation.simulated import SimulatedReply, SimulatorSetup
from evalkit.core.conversation.stop_judge import TurnCheck
from evalkit.sdk import RunResult
from evalkit.sdk.binding import inspect_task
from evalkit.sdk.runner import ROOT_SPAN_NAME, check_conversation_task, run_case
from evalkit.store.base import CaseView
from tests.fake_harness import DEFAULT_TRAJECTORY


def chat_case(turns=("more", "thanks"), **conversation):
    return CaseView(
        case_ref=1,
        case_id="chat",
        content_hash="h",
        input={"question": "hi"},
        conversation={"user": {"mode": "scripted", "turns": list(turns)}, **conversation},
    )


def traced():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


async def run(task, case=None, provider=None, **kwargs):
    provider = provider or traced()[0]
    return await run_case(
        task,
        inspect_task(task),
        blob=None,
        case=case or chat_case(),
        repetition=1,
        exp_id=7,
        model=None,
        provider=provider,
        agent="helper",
        **kwargs,
    )


async def test_each_turn_shares_one_session_and_numbers_turns():
    calls = []

    def task(messages, metadata):
        calls.append((list(messages), dict(metadata)))
        return f"a{metadata['turn']}"

    outcome = await run(task)
    assert [len(m) for m, _ in calls] == [1, 3, 5]
    assert calls[-1][0] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "more"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "thanks"},
    ]
    assert [meta["turn"] for _, meta in calls] == [1, 2, 3]
    sessions = {meta["session_id"] for _, meta in calls}
    assert sessions == {outcome.session_id}
    assert outcome.run_id == outcome.session_id
    assert outcome.status == "completed"
    assert outcome.answer == "a3"


async def test_root_span_per_turn_carries_session_and_turn():
    provider, exporter = traced()
    outcome = await run(lambda messages: "ok", provider=provider)
    roots = [s for s in exporter.get_finished_spans() if s.name == ROOT_SPAN_NAME]
    assert [s.attributes["evalkit.turn"] for s in roots] == [1, 2, 3]
    assert {s.attributes["session.id"] for s in roots} == {outcome.session_id}
    assert {s.attributes["evalkit.agent"] for s in roots} == {"helper"}
    assert len({s.context.trace_id for s in roots}) == 3
    assert outcome.conversation is not None
    assert outcome.conversation["turn_run_ids"] == [
        format(s.context.span_id, "016x") for s in roots
    ]


async def test_mismatched_task_session_ids_fail_the_run():
    def task(messages, metadata):
        return RunResult(answer="x", session_id=f"own-{metadata['turn']}")

    outcome = await run(task)
    assert outcome.status == "failed"
    assert "a conversation is one session" in (outcome.error or "")
    assert outcome.session_id is None


async def test_the_task_s_own_session_id_on_every_turn_is_the_run_s():
    outcome = await run(lambda messages: RunResult(answer="x", session_id="mine"))
    assert outcome.status == "completed"
    assert outcome.session_id == "mine"


async def test_pushed_trajectories_are_merged_and_a_turn_without_one_is_noted():
    every = await run(lambda messages: RunResult(answer="x", trajectory=DEFAULT_TRAJECTORY))
    assert every.trajectory is not None and not every.reads_session
    turns = every.trajectory["extra"]["conversation_turns"]
    assert [t["turn"] for t in turns] == [1, 2, 3]
    users = [s["message"] for s in every.trajectory["steps"] if s["source"] == "user"]
    assert [u for u in users if u in {"hi", "more", "thanks"}] == ["hi", "more", "thanks"]

    def some(messages, metadata):
        pushed = DEFAULT_TRAJECTORY if metadata["turn"] == 1 else None
        return RunResult(answer="x", trajectory=pushed)

    outcome = await run(some)
    assert outcome.reads_session
    assert outcome.trajectory is not None
    assert outcome.trajectory["extra"]["conversation_missing_turns"] == [2, 3]
    assert outcome.trajectory_note == "turns 2, 3 have no trajectory"


def whole_session(messages, metadata):
    said = [*messages, {"role": "assistant", "content": f"a{metadata['turn']}"}]
    source = {"user": "user", "assistant": "agent"}
    return {
        "schema_version": "ATIF-v1.8",
        "agent": {"name": "bot"},
        "steps": [
            {"step_id": i, "source": source[m["role"]], "message": m["content"]}
            for i, m in enumerate(said, 1)
        ],
        "final_metrics": {"total_prompt_tokens": 10 * metadata["turn"]},
    }


async def test_a_session_trajectory_agent_keeps_only_the_last_one_it_pushed():
    def task(messages, metadata):
        return RunResult(
            answer=f"a{metadata['turn']}", trajectory=whole_session(messages, metadata)
        )

    outcome = await run(task, session_trajectory=True)
    assert outcome.trajectory is not None
    assert [s["message"] for s in outcome.trajectory["steps"]] == [
        "hi",
        "a1",
        "more",
        "a2",
        "thanks",
        "a3",
    ]
    assert outcome.trajectory["final_metrics"]["total_prompt_tokens"] == 30
    assert outcome.trajectory_note is None


async def test_a_session_trajectory_is_split_by_the_messages_sent():
    def task(messages, metadata):
        pushed = whole_session(messages, metadata)
        reminder = {"step_id": 0, "source": "user", "message": "<reminder>"}
        steps = [pushed["steps"][0], reminder, *pushed["steps"][1:]]
        pushed["steps"] = [{**step, "step_id": i} for i, step in enumerate(steps, 1)]
        return RunResult(answer=f"a{metadata['turn']}", trajectory=pushed)

    outcome = await run(task, session_trajectory=True)
    assert outcome.trajectory is not None
    turns = outcome.trajectory["extra"]["conversation_turns"]
    assert [t["first_step_id"] for t in turns] == [1, 4, 6]


async def test_a_session_trajectory_that_misses_turns_gets_a_note():
    def task(messages, metadata):
        pushed = whole_session(messages, metadata) if metadata["turn"] == 1 else None
        return RunResult(answer=f"a{metadata['turn']}", trajectory=pushed)

    outcome = await run(task, session_trajectory=True)
    assert outcome.trajectory is not None
    assert outcome.trajectory_note == "the session trajectory holds 1 user messages for 3 turns"


async def test_an_invalid_pushed_trajectory_is_kept_for_the_run_to_reject():
    bad = {"schema_version": "nope", "steps": []}
    outcome = await run(lambda messages: RunResult(answer="x", trajectory=bad))
    assert outcome.trajectory == bad


async def test_result_ended_stops_the_conversation():
    calls = []

    def task(messages):
        calls.append(messages)
        return RunResult(answer="bye", ended=True)

    outcome = await run(task)
    assert len(calls) == 1
    assert outcome.conversation is not None
    assert outcome.conversation["ended_by"] == "agent_ended"


async def test_a_failing_turn_fails_the_run_with_its_turn():
    def task(messages, metadata):
        if metadata["turn"] == 2:
            raise RuntimeError("down")
        return "ok"

    outcome = await run(task)
    assert outcome.status == "failed"
    assert outcome.error == "turn 2: RuntimeError: down"
    assert outcome.conversation is not None
    assert outcome.conversation["ended_by"] == "error"


async def test_metrics_conversation_shape():
    outcome = await run(lambda messages: "ok", case=chat_case(turns=("more",)))
    record = outcome.conversation
    assert record is not None
    assert set(record) == {
        "turns",
        "max_turns",
        "ended_by",
        "reason",
        "mode",
        "turn_run_ids",
        "turn_started_at",
        "turn_wall_ms",
        "session_id",
        "user_messages",
        "simulator",
        "stop_judge",
        "truncated",
        "notes",
    }
    assert record["turns"] == 2
    assert record["mode"] == "scripted"
    assert len(record["turn_started_at"]) == 2
    assert all(isinstance(stamp, str) for stamp in record["turn_started_at"])
    assert record["session_id"] == outcome.session_id
    assert record["user_messages"] == ["hi", "more"]


async def test_golden_case_gets_history_and_question_once():
    calls = []
    case = CaseView(
        case_ref=1,
        case_id="golden",
        content_hash="h",
        input={"question": "and now?"},
        conversation={
            "user": {"mode": "golden"},
            "history": [
                {"role": "user", "content": "h1"},
                {"role": "assistant", "content": "h2"},
            ],
        },
    )

    def task(messages):
        calls.append(messages)
        return "answer"

    outcome = await run(task, case=case)
    assert calls == [
        [
            {"role": "user", "content": "h1"},
            {"role": "assistant", "content": "h2"},
            {"role": "user", "content": "and now?"},
        ]
    ]
    assert outcome.conversation is not None
    assert outcome.conversation["user_messages"] == ["and now?"]


def test_task_without_messages_is_refused_before_running():
    with pytest.raises(TypeError, match="chat need a task with a `messages` parameter"):
        check_conversation_task(inspect_task(lambda input: input), [chat_case()])
    check_conversation_task(inspect_task(lambda messages: messages), [chat_case()])
    single = CaseView(case_ref=2, case_id="one", content_hash="h", input={"question": "q"})
    check_conversation_task(inspect_task(lambda input: input), [single])


def test_sdk_agents_and_harnesses_that_accept_conversations_hold_them():
    sdk = Capabilities(
        contract_version=SDK_CONTRACT_VERSION, agent="a", provides=Provides(trajectory=True)
    )
    harness = Capabilities(contract_version="1", agent="a", accepts=Accepts(files=True))
    chatty = Capabilities(
        contract_version="1",
        agent="a",
        accepts=Accepts(conversation=True),
        provides=Provides(trajectory=True),
    )
    stepless = chatty.model_copy(update={"provides": Provides(trajectory=False)})
    assert supports_conversation(sdk, traced=False)
    assert not supports_conversation(harness, traced=False)
    assert supports_conversation(chatty, traced=False)
    assert not supports_conversation(stepless, traced=False)
    assert not supports_conversation(chatty, traced=True)


async def test_a_task_session_on_some_turns_only_fails_the_run():
    def task(messages, metadata):
        return RunResult(answer="x", session_id="mine" if metadata["turn"] == 1 else None)

    outcome = await run(task)
    assert outcome.status == "failed"
    assert "a conversation is one session" in (outcome.error or "")


async def test_turn_marks_start_at_each_turn_s_root_span():
    provider, exporter = traced()
    outcome = await run(lambda messages: "ok", provider=provider)
    roots = [s for s in exporter.get_finished_spans() if s.name == ROOT_SPAN_NAME]
    assert [m.user for m in outcome.turn_marks] == ["hi", "more", "thanks"]
    assert [m.answer for m in outcome.turn_marks] == ["ok", "ok", "ok"]
    assert all(m.finished is not None and m.finished > m.started for m in outcome.turn_marks)
    marks = [m.started.timestamp() * 1e6 for m in outcome.turn_marks]
    assert all(abs(m - s.start_time / 1000) <= 1 for m, s in zip(marks, roots, strict=True))


async def test_a_simulated_user_plays_the_sdk_conversation_in_its_session(monkeypatch):
    replies = iter(
        [
            SimulatedReply(message="Order A-1.", stop=None, revealed=[]),
            SimulatedReply(message="", stop="done", reason="sorted", revealed=[]),
        ]
    )
    sessions = []

    async def fake(*args, **kwargs):
        sessions.append(kwargs["session_id"])
        kwargs["usage"].input_tokens += 10
        return next(replies), kwargs["usage"]

    monkeypatch.setattr(simulated, "call_judge", fake)
    monkeypatch.setattr(simulated, "CONVERSATION_CHARS", 10)
    case = CaseView(
        case_ref=1,
        case_id="sim",
        content_hash="h",
        input={"question": "hi"},
        conversation={"user": {"mode": "simulated", "goal": "fix my order"}, "max_turns": 4},
    )
    setup = SimulatorSetup(
        judge=JudgeSettings(base_url="http://judge.test/v1", model="m"),
        api_key="k",
        settings=None,
        cost_map={"m": {"input_cost_per_token": 1e-3, "output_cost_per_token": 0}},
    )
    task = lambda messages: f"a{len(messages)}"  # noqa: E731
    outcome = await run_case(
        task,
        inspect_task(task),
        blob=None,
        case=case,
        repetition=1,
        exp_id=7,
        model=None,
        provider=traced()[0],
        agent="helper",
        simulator=setup,
    )
    assert outcome.status == "completed"
    assert outcome.answer == "a3"
    assert outcome.conversation is not None
    assert outcome.conversation["ended_by"] == "user_done"
    assert outcome.conversation["simulator"]["calls"] == 2
    assert outcome.conversation["notes"] == [
        "the conversation was too long to show the simulated user in full from message 2 on"
    ]
    assert outcome.conversation["simulator"]["cost_usd"] == pytest.approx(0.02)
    assert sessions == [outcome.session_id, outcome.session_id]


async def test_a_stuck_agent_ends_the_sdk_conversation_and_records_the_stop_judge(monkeypatch):
    sessions = []

    async def fake(*args, **kwargs):
        sessions.append(kwargs["session_id"])
        kwargs["usage"].input_tokens += 10
        return TurnCheck(reason="it ignored the order number", goal_met=False, stuck=True), kwargs[
            "usage"
        ]

    monkeypatch.setattr(stop_judge, "call_judge", fake)
    monkeypatch.setattr(stop_judge, "LAST_CHARS", 1)
    setup = SimulatorSetup(
        judge=JudgeSettings(base_url="http://judge.test/v1", model="m"),
        api_key="k",
        settings=None,
        cost_map={"m": {"input_cost_per_token": 1e-3, "output_cost_per_token": 0}},
    )
    task = lambda messages: f"a{len(messages)}"  # noqa: E731
    outcome = await run_case(
        task,
        inspect_task(task),
        blob=None,
        case=chat_case(stop_on_stuck=True),
        repetition=1,
        exp_id=7,
        model=None,
        provider=traced()[0],
        agent="helper",
        simulator=setup,
    )
    assert outcome.status == "completed"
    conversation = outcome.conversation
    assert conversation is not None
    assert (conversation["ended_by"], conversation["turns"]) == ("agent_stuck", 1)
    assert conversation["reason"] == "it ignored the order number"
    assert conversation["notes"] == [
        "the conversation was too long to show the stop judge in full from turn 1 on"
    ]
    assert conversation["simulator"] is None
    assert conversation["stop_judge"]["calls"] == 1
    assert conversation["stop_judge"]["cost_usd"] == pytest.approx(0.01)
    assert sessions == [outcome.session_id]


async def test_a_stop_checked_case_without_a_judge_is_refused():
    with pytest.raises(ValueError, match="needs a judge to check its turns"):
        await run(lambda messages: "a", chat_case(stop_on_stuck=True))
