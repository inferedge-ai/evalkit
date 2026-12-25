import asyncio

import pytest

from evalkit.contracts.conversation import ConversationSpec
from evalkit.contracts.enums import RunStatus
from evalkit.contracts.harness import InputAnswer, PendingInput
from evalkit.core.conversation.loop import drive_conversation
from evalkit.core.conversation.record import (
    ConversationRecord,
    ConversationState,
    conversation_record,
)
from evalkit.core.conversation.transport import Exchange, Message, TurnReply, TurnRequest
from evalkit.core.conversation.users import player_for
from tests.fake_harness import answered, pause


class FakeTransport:
    def __init__(self, replies=None, delay=0.0):
        self.requests: list[TurnRequest] = []
        self._replies = list(replies or [])
        self._delay = delay

    async def send_turn(self, request: TurnRequest) -> TurnReply:
        self.requests.append(request)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._replies:
            return self._replies.pop(0)
        return TurnReply(
            answer=f"a{request.turn}",
            status=RunStatus.COMPLETED,
            run_id=f"r{request.turn}",
        )


def scripted(turns, max_turns=None):
    body = {"user": {"mode": "scripted", "turns": turns}}
    if max_turns is not None:
        body["max_turns"] = max_turns
    return ConversationSpec.model_validate(body)


def golden():
    return ConversationSpec.model_validate(
        {
            "user": {"mode": "golden"},
            "history": [
                {"role": "user", "content": "h1"},
                {"role": "assistant", "content": "h2"},
            ],
        }
    )


async def drive(spec, transport, state=None, timeout=None):
    state = state if state is not None else ConversationState()
    outcome = await drive_conversation(
        transport,
        player_for(spec, {"question": "q"}),
        spec,
        state=state,
        conversation_timeout_s=timeout,
    )
    return outcome, state


async def test_scripted_sends_question_then_turns_with_growing_history():
    transport = FakeTransport()
    outcome, _ = await drive(scripted(["t2", "t3"]), transport)
    assert [len(r.messages) for r in transport.requests] == [1, 3, 5]
    assert [r.turn for r in transport.requests] == [1, 2, 3]
    assert [m.content for m in transport.requests[-1].messages] == [
        "q",
        "a1",
        "t2",
        "a2",
        "t3",
    ]
    assert outcome.ended_by == "script_end"
    assert outcome.status is RunStatus.COMPLETED
    assert outcome.answer == "a3"
    assert len(outcome.messages) == 6


async def test_golden_sends_history_plus_question_once():
    transport = FakeTransport()
    outcome, _ = await drive(golden(), transport)
    assert len(transport.requests) == 1
    assert [m.content for m in transport.requests[0].messages] == ["h1", "h2", "q"]
    assert outcome.ended_by == "script_end"
    assert [m.content for m in outcome.messages] == ["h1", "h2", "q", "a1"]


async def test_max_turns_cuts_the_script():
    transport = FakeTransport()
    outcome, _ = await drive(scripted(["t2", "t3"], max_turns=2), transport)
    assert len(transport.requests) == 2
    assert outcome.ended_by == "max_turns"
    assert outcome.status is RunStatus.COMPLETED


async def test_agent_ended_stops_early():
    transport = FakeTransport([TurnReply(answer="bye", status=RunStatus.COMPLETED, ended=True)])
    outcome, _ = await drive(scripted(["t2"]), transport)
    assert len(transport.requests) == 1
    assert outcome.ended_by == "agent_ended"
    assert outcome.status is RunStatus.COMPLETED


async def test_turn_error_stops_and_fails():
    transport = FakeTransport(
        [
            TurnReply(answer="ok", status=RunStatus.COMPLETED),
            TurnReply(error="boom", status=RunStatus.FAILED),
        ]
    )
    outcome, state = await drive(scripted(["t2", "t3"]), transport)
    assert len(transport.requests) == 2
    assert outcome.ended_by == "error"
    assert outcome.status is RunStatus.FAILED
    assert outcome.error == "turn 2: boom"
    assert [m.content for m in state.messages] == ["q", "ok", "t2"]


async def test_completed_reply_without_answer_is_an_error():
    transport = FakeTransport([TurnReply(status=RunStatus.COMPLETED)])
    outcome, _ = await drive(scripted([]), transport)
    assert outcome.ended_by == "error"
    assert outcome.error == "turn 1: no answer"


async def test_failed_turn_with_partial_answer_keeps_it_and_stops():
    transport = FakeTransport([TurnReply(answer="half", status=RunStatus.TIMEOUT)])
    outcome, _ = await drive(scripted(["t2"]), transport)
    assert len(transport.requests) == 1
    assert outcome.ended_by == "error"
    assert outcome.status is RunStatus.TIMEOUT
    assert outcome.error == "turn 1: the agent run ended timeout"
    assert outcome.messages[-1] == Message(role="assistant", content="half")


async def test_output_only_reply_becomes_json_assistant_turn():
    transport = FakeTransport([TurnReply(output={"b": 1, "a": 2}, status=RunStatus.COMPLETED)])
    outcome, _ = await drive(scripted([]), transport)
    assert outcome.messages[-1] == Message(role="assistant", content='{"a": 2, "b": 1}')
    assert outcome.output == {"b": 1, "a": 2}
    assert outcome.answer is None


async def test_empty_string_answer_is_a_turn():
    transport = FakeTransport([TurnReply(answer="", status=RunStatus.COMPLETED)])
    outcome, _ = await drive(scripted(["t2"]), transport)
    assert len(transport.requests) == 2
    assert outcome.messages[1] == Message(role="assistant", content="")


async def test_timeout_ends_with_timeout_status():
    transport = FakeTransport(delay=0.2)
    outcome, state = await drive(scripted(["t2"]), transport, timeout=0.05)
    assert outcome.ended_by == "timeout"
    assert outcome.status is RunStatus.TIMEOUT
    assert "timed out" in (outcome.error or "")
    assert [m.content for m in state.messages] == ["q"]


async def test_history_list_is_not_mutated():
    spec = golden()
    before = list(spec.history)
    await drive(spec, FakeTransport())
    assert spec.history == before


async def test_cancel_mid_conversation_leaves_partial_state():
    gate = asyncio.Event()

    class Blocking(FakeTransport):
        async def send_turn(self, request):
            if request.turn == 2:
                gate.set()
                await asyncio.Event().wait()
            return await super().send_turn(request)

    state = ConversationState()
    task = asyncio.create_task(drive(scripted(["t2"]), Blocking(), state=state))
    await gate.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [m.content for m in state.messages] == ["q", "a1", "t2"]
    assert state.run_ids == ["r1"]
    record = conversation_record(scripted(["t2"]), state, ended_by="cancelled", session_id="s")
    assert record.turns == 2
    assert record.ended_by == "cancelled"
    assert record.turn_run_ids == ["r1"]
    assert record.turn_started_at is not None and len(record.turn_started_at) == 2
    assert record.turn_wall_ms is None


async def test_record_keeps_when_each_turn_started_and_how_long_it_took():
    replies = [
        TurnReply(answer="a1", status=RunStatus.COMPLETED, wall_ms=900),
        TurnReply(answer="a2", status=RunStatus.COMPLETED, wall_ms=1200),
    ]
    spec = scripted(["t2"])
    _, state = await drive(spec, FakeTransport(replies))
    record = conversation_record(spec, state, ended_by="script_end", session_id="s")
    assert record.turn_wall_ms == [900, 1200]
    started = record.turn_started_at
    assert started is not None and len(started) == 2
    assert started[0] <= started[1]
    assert all(moment.tzinfo is not None for moment in started)


async def test_turn_times_survive_the_stored_json():
    spec = scripted(["t2"])
    _, state = await drive(spec, FakeTransport())
    record = conversation_record(spec, state, ended_by="script_end", session_id="s")
    stored = record.model_dump(mode="json")
    assert ConversationRecord.model_validate(stored) == record


async def test_a_record_stored_without_turn_times_still_reads():
    spec = scripted(["t2"])
    _, state = await drive(spec, FakeTransport())
    stored = conversation_record(spec, state, ended_by="script_end", session_id="s").model_dump(
        mode="json", exclude={"turn_started_at", "turn_wall_ms"}
    )
    read = ConversationRecord.model_validate(stored)
    assert read.turn_started_at is None
    assert read.turn_wall_ms is None


async def test_record_counts_user_turns_after_golden_history():
    spec = golden()
    _, state = await drive(spec, FakeTransport())
    record = conversation_record(spec, state, ended_by="script_end", session_id="s")
    assert len(record.user_messages) == 1
    assert record.turns == 1
    assert record.max_turns == 1
    assert record.mode == "golden"
    assert record.session_id == "s"
    assert record.turn_run_ids == ["r1"]


async def test_max_turns_equal_to_the_script_ends_with_the_script():
    outcome, _ = await drive(scripted(["t2"], max_turns=2), FakeTransport())
    assert outcome.ended_by == "script_end"


async def test_max_turns_above_the_script_ends_with_the_script():
    transport = FakeTransport()
    outcome, _ = await drive(scripted(["t2"], max_turns=10), transport)
    assert len(transport.requests) == 2
    assert outcome.ended_by == "script_end"


async def test_max_turns_one_sends_only_the_question():
    transport = FakeTransport()
    outcome, _ = await drive(scripted(["t2", "t3"], max_turns=1), transport)
    assert len(transport.requests) == 1
    assert outcome.ended_by == "max_turns"


async def test_agent_ended_on_the_last_scripted_turn_wins():
    transport = FakeTransport([TurnReply(answer="bye", status=RunStatus.COMPLETED, ended=True)])
    outcome, _ = await drive(scripted([]), transport)
    assert outcome.ended_by == "agent_ended"


async def test_failed_turn_without_answer_or_error_names_the_status():
    transport = FakeTransport([TurnReply(status=RunStatus.CANCELLED)])
    outcome, _ = await drive(scripted([]), transport)
    assert outcome.status is RunStatus.FAILED
    assert outcome.error == "turn 1: the agent run ended cancelled"


async def test_empty_answer_on_the_last_turn_is_the_answer():
    transport = FakeTransport([TurnReply(answer="", status=RunStatus.COMPLETED)])
    outcome, _ = await drive(scripted([]), transport)
    assert outcome.answer == ""
    assert outcome.status is RunStatus.COMPLETED


async def test_a_transport_timeout_is_not_the_conversation_timeout():
    class Raising(FakeTransport):
        async def send_turn(self, request):
            raise TimeoutError

    with pytest.raises(TimeoutError):
        await drive(scripted([]), Raising())
    with pytest.raises(TimeoutError):
        await drive(scripted([]), Raising(), timeout=30)


async def test_timeout_keeps_the_completed_turns():
    class SlowSecond(FakeTransport):
        async def send_turn(self, request):
            if request.turn == 2:
                await asyncio.sleep(1)
            return await super().send_turn(request)

    spec = scripted(["t2"])
    outcome, state = await drive(spec, SlowSecond(), timeout=0.1)
    assert outcome.ended_by == "timeout"
    assert outcome.answer == "a1"
    assert state.run_ids == ["r1"]
    record = conversation_record(spec, state, ended_by="timeout", session_id=None)
    assert record.turns == 2


async def test_a_used_state_is_refused():
    state = ConversationState(messages=[Message(role="user", content="old")])
    with pytest.raises(ValueError, match="empty ConversationState"):
        await drive(scripted([]), FakeTransport(), state=state)


def exchange(pause_id, *labels, **changes):
    pending = PendingInput.model_validate(pause(pause_id, *labels, **changes))
    return Exchange(pending=pending, answer=answered(pause_id, labels[0]))


async def test_a_pause_joins_the_messages_between_the_user_and_the_reply():
    paused = TurnReply(
        answer="a1",
        status=RunStatus.COMPLETED,
        exchanges=(exchange("p1", "EU", "US", message="Two regions."), exchange("p2", "Yes")),
    )
    transport = FakeTransport([paused])
    outcome, state = await drive(scripted(["t2"]), transport)
    assert [(m.role, m.content, m.in_run) for m in outcome.messages] == [
        ("user", "q", False),
        ("assistant", "Two regions.\n\nWhich one for p1?\n- EU\n- US", True),
        ("user", "EU", True),
        ("assistant", "Which one for p2?\n- Yes", True),
        ("user", "Yes", True),
        ("assistant", "a1", False),
        ("user", "t2", False),
        ("assistant", "a2", False),
    ]
    assert transport.requests[1].turn == 2
    assert [m.content for m in transport.requests[1].messages] == [
        m.content for m in outcome.messages[:-1]
    ]
    assert len(state.replies) == len(state.started_at) == 2


async def test_pauses_do_not_count_towards_max_turns():
    paused = TurnReply(answer="a1", status=RunStatus.COMPLETED, exchanges=(exchange("p1", "EU"),))
    transport = FakeTransport([paused, paused])
    outcome, _ = await drive(scripted(["t2", "t3"], max_turns=2), transport)
    assert (len(transport.requests), outcome.ended_by) == (2, "max_turns")


async def test_an_answer_that_failed_makes_the_run_invalid():
    failed = TurnReply(
        status=RunStatus.CANCELLED,
        invalid_reason="simulated user failed: down",
        exchanges=(exchange("p1", "EU"),),
    )
    outcome, state = await drive(scripted(["t2"]), FakeTransport([failed]))
    assert outcome.ended_by == "simulator_error"
    assert outcome.status is RunStatus.CANCELLED
    assert outcome.invalid_reason == "simulated user failed: down"
    assert outcome.error is None
    assert [m.content for m in state.messages if not m.in_run] == ["q"]


def test_several_questions_are_answered_by_name():
    pending = PendingInput.model_validate(
        {
            "id": "p1",
            "questions": [
                {
                    "id": "a",
                    "text": "Which data?",
                    "multi_select": True,
                    "options": [{"label": "Price", "description": "daily"}, {"label": "Volume"}],
                },
                {"id": "b", "text": "What name?"},
            ],
        }
    )
    answer = InputAnswer.model_validate(
        {
            "id": "p1",
            "answers": [
                {"question_id": "a", "selected": ["Price", "Volume"], "text": "and news"},
                {"question_id": "b", "text": "Alpha"},
            ],
        }
    )
    asked, said = Exchange(pending=pending, answer=answer).messages()
    assert asked.content == "Which data?\n- Price: daily\n- Volume\n\nWhat name?"
    assert said.content == "Which data? Price, Volume, and news\nWhat name? Alpha"


def test_the_in_run_marker_is_not_dumped():
    assert Message(role="user", content="EU", in_run=True).model_dump() == {
        "role": "user",
        "content": "EU",
    }
