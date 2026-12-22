import pytest

from evalkit.contracts.conversation import ConversationSpec
from evalkit.core.conversation.record import (
    MAX_MESSAGE_CHARS,
    ConversationRecord,
    ConversationState,
    conversation_record,
    turn_limit,
)
from evalkit.core.conversation.transport import Message


def scripted(turns=(), max_turns=None):
    body: dict = {"user": {"mode": "scripted", "turns": list(turns)}}
    if max_turns is not None:
        body["max_turns"] = max_turns
    return ConversationSpec.model_validate(body)


def state_of(*contents):
    roles = ["user", "assistant"]
    return ConversationState(
        messages=[Message(role=roles[i % 2], content=c) for i, c in enumerate(contents)]
    )


def test_record_round_trips_through_json():
    record = conversation_record(
        scripted(["b"]), state_of("a", "", "b"), ended_by="max_turns", session_id="s", reason="r"
    )
    dumped = record.model_dump(mode="json")
    assert ConversationRecord.model_validate(dumped) == record
    assert dumped["turns"] == 2
    assert dumped["history_len"] == 0
    assert dumped["reason"] == "r"
    assert dumped["session_id"] == "s"
    assert dumped["simulator"] is None
    assert dumped["stop_judge"] is None
    assert dumped["truncated"] is False


def test_long_messages_are_capped_and_flagged():
    long = "x" * (MAX_MESSAGE_CHARS + 5)
    record = conversation_record(
        scripted(), state_of("hi", long), ended_by="script_end", session_id=None
    )
    assert len(record.messages[1].content) == MAX_MESSAGE_CHARS
    assert record.messages[0].content == "hi"
    assert record.truncated is True


def test_a_message_at_the_cap_is_not_flagged():
    exact = "x" * MAX_MESSAGE_CHARS
    record = conversation_record(
        scripted(), state_of("hi", exact), ended_by="script_end", session_id=None
    )
    assert record.messages[1].content == exact
    assert record.truncated is False


def test_turn_limit_never_exceeds_the_script():
    assert turn_limit(scripted(["b", "c"])) == 3
    assert turn_limit(scripted(["b", "c"], max_turns=2)) == 2
    assert turn_limit(scripted(["b", "c"], max_turns=10)) == 3


def test_turn_limit_of_a_simulated_user_is_max_turns():
    spec = ConversationSpec.model_validate(
        {"user": {"mode": "hybrid", "goal": "g", "turns": ["b"]}, "max_turns": 7}
    )
    assert turn_limit(spec) == 7


def test_turn_limit_refuses_a_simulated_user_without_max_turns():
    spec = ConversationSpec.model_validate({"user": {"mode": "simulated", "goal": "g"}})
    with pytest.raises(ValueError, match="simulated mode needs max_turns"):
        turn_limit(spec)


def test_state_starts_empty_and_is_independent():
    first, second = ConversationState(), ConversationState()
    first.messages.append(Message(role="user", content="hi"))
    first.run_ids.append("r1")
    assert second.messages == []
    assert second.run_ids == []
    assert second.replies == []


def test_turn_limit_refuses_a_hybrid_user_without_max_turns():
    spec = ConversationSpec.model_validate(
        {"user": {"mode": "hybrid", "turns": ["Hi"], "goal": "refund"}}
    )
    with pytest.raises(ValueError, match="hybrid mode needs max_turns"):
        turn_limit(spec)
