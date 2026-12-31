import httpx2

from evalkit.contracts.harness import RunMetadata
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.conversation import simulated, stop_judge
from evalkit.core.conversation.harness_run import converse_on_harness
from evalkit.core.conversation.simulated import (
    QuestionReply,
    SimulatedAnswer,
    SimulatedReply,
    SimulatorSetup,
)
from evalkit.core.conversation.stop_judge import TurnCheck
from evalkit.core.harness import HarnessClient
from tests.fake_agents import FAKE_SETTINGS, fake_agent
from tests.fake_harness import FakeHarness, pause


async def converse(conversation, fake=None):
    fake = fake or FakeHarness(conversation="stateless")
    client = HarnessClient(
        fake_agent(settings=FAKE_SETTINGS),
        "client-key",
        transport=httpx2.ASGITransport(app=fake.app),
    )
    return await converse_on_harness(
        client,
        await client.capabilities(),
        conversation,
        input={"question": "hi"},
        files=None,
        file_refs=None,
        model=None,
        metadata=RunMetadata(experiment_id="7", case_id="c", repetition=0),
        simulator=SimulatorSetup(
            judge=JudgeSettings(base_url="http://judge.test/v1", model="m"),
            api_key="k",
            settings=None,
            cost_map={},
        ),
    )


async def test_the_run_notes_a_conversation_the_simulated_user_did_not_see_in_full(monkeypatch):
    replies = iter(
        [
            SimulatedReply(message="And the zip?", stop=None, revealed=[]),
            SimulatedReply(message="", stop="done", revealed=[]),
        ]
    )

    async def fake(*args, **kwargs):
        return next(replies), kwargs["usage"]

    monkeypatch.setattr(simulated, "call_judge", fake)
    monkeypatch.setattr(simulated, "CONVERSATION_CHARS", 10)
    run = await converse({"user": {"mode": "simulated", "goal": "fix my order"}, "max_turns": 3})
    conversation = run.conversation
    assert conversation["ended_by"] == "user_done"
    assert conversation["notes"] == [
        "the conversation was too long to show the simulated user in full from message 2 on"
    ]


async def test_the_run_notes_a_reply_the_stop_judge_did_not_see_in_full(monkeypatch):
    async def fake(*args, **kwargs):
        return TurnCheck(reason="r", goal_met=False, stuck=True), kwargs["usage"]

    monkeypatch.setattr(stop_judge, "call_judge", fake)
    monkeypatch.setattr(stop_judge, "LAST_CHARS", 1)
    run = await converse({"user": {"mode": "scripted", "turns": ["more"]}, "stop_on_stuck": True})
    conversation = run.conversation
    assert conversation["ended_by"] == "agent_stuck"
    assert conversation["notes"] == [
        "the conversation was too long to show the stop judge in full from turn 1 on"
    ]


SIMULATED = {"user": {"mode": "simulated", "goal": "fix my order"}, "max_turns": 3}
DONE = SimulatedReply(message="", stop="done", revealed=[])


def play(monkeypatch, *replies):
    left = iter(replies)

    async def fake(*args, **kwargs):
        found = next(left)
        assert isinstance(found, kwargs["output_type"])
        return found, kwargs["usage"]

    monkeypatch.setattr(simulated, "call_judge", fake)


def picks(choice):
    reply = QuestionReply(question=1, choices=[choice], text=None, revealed=[])
    return SimulatedAnswer(reason="r", answers=[reply])


async def test_a_conversation_pauses_twice_in_one_run_and_records_both_answers(monkeypatch):
    play(monkeypatch, picks(2), picks(1), DONE)
    fake = FakeHarness(
        conversation="stateless", pauses=[pause("p1", "EU", "US"), pause("p2", "Approve", "No")]
    )
    run = await converse(SIMULATED, fake)

    assert (run.status, run.answer, run.invalid_reason) == ("completed", "reply 1: hi", None)
    assert list(fake.runs) == [run.harness_run_id] == ["sess-1"]
    conversation = run.conversation
    assert (conversation["ended_by"], conversation["turns"]) == ("user_done", 1)
    assert conversation["user_messages"] == ["hi"]
    assert conversation["turn_run_ids"] == ["sess-1"]
    assert [(p["turn"], p["id"], p["answers"][0]["selected"]) for p in conversation["pauses"]] == [
        (1, "p1", ["US"]),
        (1, "p2", ["Approve"]),
    ]
    assert conversation["simulator"]["calls"] == 3


async def test_an_answer_that_breaks_its_rules_twice_invalidates_the_first_turn(monkeypatch):
    play(monkeypatch, picks(9), picks(9))
    fake = FakeHarness(conversation="stateless", pauses=[pause("p1", "EU")])
    run = await converse(SIMULATED, fake)
    assert run.status == "cancelled"
    assert run.invalid_reason == (
        "simulated user failed: the simulated user broke its rules twice: "
        "question 1: there is no choice 9"
    )
    assert run.conversation["ended_by"] == "simulator_error"
    assert fake.stop_calls == ["sess-1"]


async def test_a_scripted_case_never_asks_for_questions():
    fake = FakeHarness(conversation="stateless", pauses=[pause("p1", "EU")])
    run = await converse({"user": {"mode": "scripted", "turns": ["more"]}}, fake)
    assert run.status == "completed"
    assert all("user_input" not in sent for sent in fake.received_payloads.values())
    assert "pauses" not in run.conversation


async def test_a_hybrid_case_answers_while_its_script_is_played(monkeypatch):
    play(monkeypatch, picks(1), DONE)
    fake = FakeHarness(conversation="stateless", pauses=[pause("p1", "EU")])
    case = {**SIMULATED, "user": {"mode": "hybrid", "goal": "g", "turns": ["more"]}}
    run = await converse(case, fake)
    assert run.conversation["turns"] == 2
    assert [sent["user_input"] for sent in fake.received_payloads.values()] == [True, True]
    assert len(run.conversation["pauses"]) == 1
