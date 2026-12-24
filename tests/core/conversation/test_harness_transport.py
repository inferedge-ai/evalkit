import asyncio
import io

import httpx2
import pytest

from evalkit.contracts.enums import RunStatus, TrajectoryStatus
from evalkit.contracts.harness import RunMetadata
from evalkit.contracts.settings import AgentSettings
from evalkit.core.conversation.harness_transport import HarnessTransport
from evalkit.core.conversation.players import PlayerFailed
from evalkit.core.conversation.trajectory_merge import messages_only
from evalkit.core.conversation.transport import Message, TurnRequest
from evalkit.core.harness import HarnessClient
from tests.fake_agents import FAKE_SETTINGS, fake_agent
from tests.fake_harness import FakeHarness, answered, pause

INPUT = {"question": "plan a trip"}
METADATA = RunMetadata(experiment_id="7", case_id="trip", repetition=0)


class FailingPolls(httpx2.AsyncBaseTransport):
    def __init__(self, inner: httpx2.AsyncBaseTransport):
        self.inner = inner
        self.fail = False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.fail and request.method == "GET":
            return httpx2.Response(503, request=request)
        return await self.inner.handle_async_request(request)


async def transport_for(
    fake: FakeHarness,
    *,
    files: list | None = None,
    conversation_timeout_s: float | None = None,
    settings: AgentSettings = FAKE_SETTINGS,
    http: httpx2.AsyncBaseTransport | None = None,
    answer=None,
) -> HarnessTransport:
    client = HarnessClient(
        fake_agent(settings=settings),
        "client-key",
        transport=http or httpx2.ASGITransport(app=fake.app),
    )
    return HarnessTransport(
        client,
        await client.capabilities(),
        input=INPUT,
        files=files,
        file_refs=None,
        model=None,
        metadata=METADATA,
        conversation_timeout_s=conversation_timeout_s,
        answer=answer,
    )


def request(turn: int, *contents: str) -> TurnRequest:
    roles = ["user", "assistant"]
    messages = tuple(
        Message(role=roles[i % 2], content=content) for i, content in enumerate(contents)
    )
    return TurnRequest(turn=turn, messages=messages)


async def two_turns(transport: HarnessTransport):
    first = await transport.send_turn(request(1, "hi"))
    second = await transport.send_turn(request(2, "hi", first.answer or "", "more"))
    return first, second


async def test_turn_one_sends_input_files_and_one_message():
    fake = FakeHarness(conversation="stateless")
    transport = await transport_for(fake, files=[("notes.txt", io.BytesIO(b"abc"))])

    reply = await transport.send_turn(request(1, "hi"))

    assert reply.status == RunStatus.COMPLETED
    assert reply.answer == "reply 1: hi"
    payload = fake.received_payloads[reply.run_id or ""]
    assert payload["input"] == INPUT
    assert payload["conversation"] == {"messages": [{"role": "user", "content": "hi"}]}
    assert payload["metadata"]["turn"] == 1
    assert fake.received_files[reply.run_id or ""] == [("notes.txt", b"abc")]


async def test_later_turns_send_session_and_full_history_with_the_same_input():
    fake = FakeHarness(conversation="stateless")
    transport = await transport_for(fake)

    first, second = await two_turns(transport)

    payload = fake.received_payloads[second.run_id or ""]
    assert payload["input"] == INPUT
    assert payload["metadata"]["turn"] == 2
    assert payload["conversation"] == {
        "session_id": "conv-1",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "reply 1: hi"},
            {"role": "user", "content": "more"},
        ],
    }
    assert first.session_id == second.session_id == "conv-1"
    assert transport.session_id == "conv-1"


async def test_each_turn_returns_a_fresh_run_id_and_ended_from_status():
    fake = FakeHarness(conversation="stateless", end_after_turns=2)
    transport = await transport_for(fake)

    first, second = await two_turns(transport)

    assert first.run_id != second.run_id
    assert transport.run_ids == [first.run_id, second.run_id]
    assert (first.ended, second.ended) == (False, True)


async def test_reused_run_id_fails_the_turn_as_a_protocol_violation():
    fake = FakeHarness(conversation="stateless", reuse_run_id_on_turn=2)
    transport = await transport_for(fake)

    first, second = await two_turns(transport)

    assert second.status == RunStatus.FAILED
    assert second.error == (
        f"harness protocol violation: turn 2 returned run id {first.run_id}, "
        "which an earlier turn of this conversation already used"
    )
    assert transport.run_ids == [first.run_id]
    assert fake.stop_calls == []


async def test_missing_session_id_on_turn_one_fails():
    fake = FakeHarness(conversation="stateless", omit_session_id=True)
    transport = await transport_for(fake)

    reply = await transport.send_turn(request(1, "hi"))

    assert reply.status == RunStatus.FAILED
    assert reply.error == "harness protocol violation: turn 1 returned no session_id"
    assert fake.stop_calls == ["sess-1"]
    assert await transport.fetch_trajectory() == (None, None, None)


async def test_a_different_session_id_on_a_later_turn_fails_and_stops_that_run():
    fake = FakeHarness(conversation="stateless", session_id_on_turn={2: "conv-9"})
    transport = await transport_for(fake)

    first, second = await two_turns(transport)

    assert second.status == RunStatus.FAILED
    assert second.error == (
        "harness protocol violation: turn 2 returned session_id conv-9, "
        "but the conversation is in session conv-1"
    )
    assert transport.session_id == "conv-1"
    assert transport.run_ids == [first.run_id]
    assert fake.stop_calls == ["sess-2"]


async def test_model_change_on_a_completed_turn_warns():
    fake = FakeHarness(conversation="stateless", model_by_turn={2: "fake/model-2"})
    transport = await transport_for(fake)

    first, second = await two_turns(transport)

    assert second.status == RunStatus.COMPLETED
    assert (first.model, second.model) == ("fake/model-1", "fake/model-2")
    assert transport.notes == ["turn 2 ran on fake/model-2, turn 1 on fake/model-1"]


async def test_model_on_a_failed_turn_is_not_compared():
    fake = FakeHarness(conversation="stateless", model_by_turn={1: "fake/default"}, fail_on_turn=1)
    transport = await transport_for(fake)

    first, second = await two_turns(transport)

    assert first.status == RunStatus.FAILED
    assert first.error == "agent crashed"
    assert second.status == RunStatus.COMPLETED
    assert transport.notes == []


async def test_conversation_deadline_shortens_the_turn_poll_and_stops_it():
    fake = FakeHarness(conversation="stateless", complete_after_polls=10**9)
    transport = await transport_for(fake, conversation_timeout_s=0.05)

    reply = await transport.send_turn(request(1, "hi"))

    assert reply.status == RunStatus.TIMEOUT
    assert reply.error == "conversation timed out after 0.05s"
    assert transport.timed_out
    assert fake.stop_calls == [reply.run_id]


async def test_run_timeout_within_the_conversation_budget_is_a_run_timeout():
    fake = FakeHarness(conversation="stateless", complete_after_polls=10**9)
    settings = FAKE_SETTINGS.model_copy(update={"run_timeout_seconds": 0})
    transport = await transport_for(fake, conversation_timeout_s=3600, settings=settings)

    reply = await transport.send_turn(request(1, "hi"))

    assert reply.status == RunStatus.TIMEOUT
    assert reply.error == "run timed out after 0s"
    assert not transport.timed_out


async def test_a_turn_after_the_deadline_starts_no_run():
    fake = FakeHarness(conversation="stateless")
    transport = await transport_for(fake, conversation_timeout_s=0)

    reply = await transport.send_turn(request(1, "hi"))

    assert reply.status == RunStatus.TIMEOUT
    assert reply.error == "conversation timed out after 0s"
    assert transport.timed_out
    assert fake.runs == {}


async def test_cancelling_a_turn_stops_its_run():
    fake = FakeHarness(conversation="stateless", complete_after_polls=10**9)
    transport = await transport_for(fake)
    task = asyncio.create_task(transport.send_turn(request(1, "hi")))
    while not fake.runs or fake.runs["sess-1"]["polls"] == 0:
        await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.stop_calls == ["sess-1"]


async def test_cancelling_a_turn_without_stop_only_cancels():
    fake = FakeHarness(
        conversation="stateless",
        complete_after_polls=10**9,
        capabilities_overrides={"accepts": {"stop": False}},
    )
    transport = await transport_for(fake)
    task = asyncio.create_task(transport.send_turn(request(1, "hi")))
    while not fake.runs or fake.runs["sess-1"]["polls"] == 0:
        await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.stop_calls == []


async def test_a_poll_error_on_a_later_turn_fails_the_turn_and_stops_the_run():
    fake = FakeHarness(conversation="stateless")
    polls = FailingPolls(httpx2.ASGITransport(app=fake.app))
    transport = await transport_for(fake, http=polls)
    await transport.send_turn(request(1, "hi"))
    polls.fail = True

    reply = await transport.send_turn(request(2, "hi", "reply 1: hi", "more"))

    assert reply.status == RunStatus.FAILED
    assert reply.run_id == "sess-2"
    assert reply.error is not None
    assert reply.error.startswith("turn 2 status poll failed: harness returned 503")
    assert fake.stop_calls == ["sess-2"]


async def test_post_error_on_a_later_turn_ends_the_conversation_failed():
    fake = FakeHarness(conversation="stateless")
    transport = await transport_for(fake)
    await transport.send_turn(request(1, "hi"))
    fake.down_with = 409

    reply = await transport.send_turn(request(2, "hi", "reply 1: hi", "more"))

    assert reply.status == RunStatus.FAILED
    assert reply.error is not None
    assert reply.error.startswith("turn 2 could not start: harness returned 409")


async def test_post_error_on_turn_one_propagates():
    fake = FakeHarness(conversation="stateless")
    transport = await transport_for(fake)
    fake.down_with = 503

    with pytest.raises(httpx2.HTTPStatusError):
        await transport.send_turn(request(1, "hi"))


async def test_multipart_files_are_rewound_each_turn():
    fake = FakeHarness(conversation="stateless")
    transport = await transport_for(fake, files=[("notes.txt", io.BytesIO(b"abc"))])

    first, second = await two_turns(transport)

    assert fake.received_files[first.run_id or ""] == [("notes.txt", b"abc")]
    assert fake.received_files[second.run_id or ""] == [("notes.txt", b"abc")]


async def test_trajectory_fetch_session_mode_uses_last_run_only():
    fake = FakeHarness(conversation="stateful")
    transport = await transport_for(fake)
    await two_turns(transport)

    trajectory, status, note = await transport.fetch_trajectory()

    assert status == TrajectoryStatus.VALID
    assert note is None
    assert trajectory is not None
    users = [step.message for step in trajectory.steps if step.source == "user"]
    assert users == ["hi", "more"]


async def test_trajectory_fetch_session_mode_splits_the_turns_by_message():
    fake = FakeHarness(conversation="stateful")
    transport = await transport_for(fake)
    await two_turns(transport)
    whole = await transport._client.trajectory(transport.run_ids[-1])
    second = next(i for i, step in enumerate(whole.steps) if step.message == "more")
    added = whole.steps[0].model_copy(update={"message": "<reminder>"})
    steps = [*whole.steps[:1], added, *whole.steps[1:]]
    numbered = [
        s.model_copy(update={"step_id": i, "timestamp": None}) for i, s in enumerate(steps, 1)
    ]

    async def with_reminder(run_id):
        return whole.model_copy(update={"steps": numbered})

    transport._client.trajectory = with_reminder
    trajectory, status, _ = await transport.fetch_trajectory()

    assert status == TrajectoryStatus.VALID
    assert trajectory is not None and trajectory.extra is not None
    firsts = [turn["first_step_id"] for turn in trajectory.extra["conversation_turns"]]
    assert firsts == [1, second + 2]


async def test_trajectory_fetch_session_mode_notes_missing_turns():
    fake = FakeHarness(conversation="stateful")
    transport = await transport_for(fake)
    await two_turns(transport)
    fake.session_turns["conv-1"] = fake.session_turns["conv-1"][1:]
    fake.runs[transport.run_ids[-1]]["turn"] = 1

    trajectory, status, note = await transport.fetch_trajectory()

    assert status == TrajectoryStatus.PARTIAL
    assert note == "the session trajectory holds 1 user messages for 2 turns"


async def test_trajectory_fetch_session_mode_keeps_the_messages_when_the_fetch_fails():
    fake = FakeHarness(conversation="stateful")
    transport = await transport_for(fake)
    turns = await two_turns(transport)

    async def unreachable(run_id):
        raise httpx2.ConnectError("down")

    transport._client.trajectory = unreachable
    trajectory, status, note = await transport.fetch_trajectory()

    assert status == TrajectoryStatus.UNAVAILABLE
    assert note == "the session trajectory could not be fetched; only the messages are stored"
    assert trajectory is not None and messages_only(trajectory)
    said = [(step.source, step.message) for step in trajectory.steps]
    assert said == [
        ("user", "hi"),
        ("agent", turns[0].answer),
        ("user", "more"),
        ("agent", turns[1].answer),
    ]


async def test_trajectory_fetch_per_turn_mode_merges():
    fake = FakeHarness(conversation="stateless")
    transport = await transport_for(fake)
    await two_turns(transport)

    trajectory, status, note = await transport.fetch_trajectory()

    assert status == TrajectoryStatus.VALID
    assert trajectory is not None
    assert trajectory.session_id == "conv-1"
    users = [step.message for step in trajectory.steps if step.source == "user"]
    assert users == ["hi", "more"]


async def test_trajectory_fetch_per_turn_mode_marks_a_missing_turn_partial():
    fake = FakeHarness(conversation="stateless")
    transport = await transport_for(fake)
    await two_turns(transport)
    fake.runs[transport.run_ids[0]]["trajectory_error"] = True

    trajectory, status, note = await transport.fetch_trajectory()

    assert status == TrajectoryStatus.PARTIAL
    assert trajectory is not None
    assert note is not None


async def test_trajectory_fetch_is_skipped_without_the_capability():
    fake = FakeHarness(
        conversation="stateless", capabilities_overrides={"provides": {"trajectory": False}}
    )
    transport = await transport_for(fake)
    await two_turns(transport)

    assert await transport.fetch_trajectory() == (None, None, None)


class PicksFirst:
    def __init__(self, fail_on: int | None = None) -> None:
        self.seen: list[list[str]] = []
        self.fail_on = fail_on

    async def __call__(self, pending, messages):
        self.seen.append([m.content for m in messages])
        if len(self.seen) == self.fail_on:
            raise PlayerFailed("down")
        return answered(pending.id, pending.questions[0].options[0].label)


async def test_pauses_are_answered_inside_the_turns_run():
    fake = FakeHarness(conversation="stateless", pauses=[pause("p1", "EU"), pause("p2", "Yes")])
    answer = PicksFirst()
    transport = await transport_for(fake, answer=answer)

    reply = await transport.send_turn(request(1, "hi"))

    assert (reply.status, reply.answer) == (RunStatus.COMPLETED, "reply 1: hi")
    assert transport.run_ids == [reply.run_id] == list(fake.runs)
    assert fake.received_payloads[reply.run_id or ""]["user_input"] is True
    assert [e.answer for e in reply.exchanges] == [answered("p1", "EU"), answered("p2", "Yes")]
    assert answer.seen == [["hi"], ["hi", "Which one for p1?\n- EU", "EU"]]


async def test_the_flag_needs_someone_to_answer():
    fake = FakeHarness(conversation="stateless", pauses=[pause("p1", "EU")])
    reply = await (await transport_for(fake)).send_turn(request(1, "hi"))
    assert reply.status == RunStatus.COMPLETED
    assert "user_input" not in fake.received_payloads[reply.run_id or ""]


async def test_an_agent_without_the_capability_is_never_answered():
    fake = FakeHarness(
        conversation="stateless",
        pauses=[pause("p1", "EU")],
        pause_unasked=True,
        capabilities_overrides={"accepts": {"user_input": False}},
    )
    answer = PicksFirst()
    reply = await (await transport_for(fake, answer=answer)).send_turn(request(1, "hi"))
    assert "user_input" not in fake.received_payloads[reply.run_id or ""]
    assert reply.status == RunStatus.FAILED
    assert reply.error is not None and "nobody can answer" in reply.error
    assert reply.invalid_reason is None
    assert answer.seen == []


@pytest.mark.parametrize("turn", [1, 2])
async def test_a_failed_answer_stops_the_run_and_makes_it_invalid(turn):
    fake = FakeHarness(
        conversation="stateless", pauses=[pause("p1", "EU"), pause("p2", "Yes")], pause_on_turn=turn
    )
    transport = await transport_for(fake, answer=PicksFirst(fail_on=2))
    if turn == 2:
        await transport.send_turn(request(1, "hi"))

    reply = await transport.send_turn(request(turn, "hi"))

    assert reply.status == RunStatus.CANCELLED
    assert reply.invalid_reason == "simulated user failed: down"
    assert reply.error is None
    assert [e.answer for e in reply.exchanges] == [answered("p1", "EU")]
    assert fake.stop_calls == [reply.run_id]


@pytest.mark.parametrize("turn", [1, 2])
async def test_a_refused_answer_stops_the_run_and_makes_it_invalid(turn):
    fake = FakeHarness(
        conversation="stateless", pauses=[pause("p1", "EU")], pause_on_turn=turn, answer_status=422
    )
    transport = await transport_for(fake, answer=PicksFirst())
    if turn == 2:
        await transport.send_turn(request(1, "hi"))

    reply = await transport.send_turn(request(turn, "hi"))

    assert reply.status == RunStatus.CANCELLED
    assert reply.invalid_reason is not None
    assert reply.invalid_reason.startswith(
        "the agent did not take the simulated user's answer: harness returned 422"
    )
    assert fake.stop_calls == [reply.run_id]


async def test_a_run_that_times_out_keeps_its_answers():
    fake = FakeHarness(
        conversation="stateless", pauses=[pause("p1", "EU")], complete_after_polls=10**9
    )
    transport = await transport_for(fake, answer=PicksFirst(), conversation_timeout_s=0.3)
    reply = await transport.send_turn(request(1, "hi"))
    assert reply.status == RunStatus.TIMEOUT
    assert [e.pending.id for e in reply.exchanges] == ["p1"]


async def test_a_question_that_breaks_the_contract_stops_the_waiting_run():
    fake = FakeHarness(conversation="stateless", pauses=[pause("p1", "EU", "EU")])
    reply = await (await transport_for(fake, answer=PicksFirst())).send_turn(request(1, "hi"))
    assert reply.status == RunStatus.FAILED
    assert reply.error is not None and "two options with the same label" in reply.error
    assert fake.stop_calls == [reply.run_id]
