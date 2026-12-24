import pytest
from pydantic import ValidationError

from evalkit.contracts.harness import (
    DEFAULT_INPUT_SCHEMA,
    Accepts,
    Capabilities,
    ConversationMessage,
    FileRef,
    Provides,
    RunConversation,
    RunCreated,
    RunMetadata,
    RunRequest,
    RunStatus,
    answer_text,
    input_errors,
)


def test_accepts_file_input_is_either_flag():
    assert Accepts().file_input is False
    assert Accepts(files=True).file_input is True
    assert Accepts(file_urls=True).file_input is True


def test_run_request_carries_file_refs():
    req = RunRequest(
        input={"question": "q"}, files=[FileRef(name="a.csv", url="s3://b/fixtures/a.csv")]
    )
    assert req.model_dump(exclude_none=True)["files"] == [
        {"name": "a.csv", "url": "s3://b/fixtures/a.csv"}
    ]


SCHEMA = {
    "type": "object",
    "required": ["question", "source_type"],
    "properties": {"question": {"type": "string"}, "source_type": {"type": "string"}},
}


def test_completed_run_may_carry_only_output():
    status = RunStatus(status="completed", model="m", output={"label": "EVENT"})
    assert status.answer is None and status.output == {"label": "EVENT"}


def test_completed_run_needs_answer_or_output():
    with pytest.raises(ValidationError, match="an answer or an output"):
        RunStatus(status="completed", model="m")


def test_input_errors_report_path_and_message():
    assert input_errors(SCHEMA, {"question": "q", "source_type": "news"}) == []
    assert input_errors(SCHEMA, {"question": 1}) == [
        "<root>: 'source_type' is a required property",
        "question: 1 is not of type 'string'",
    ]


def test_capabilities_reject_invalid_input_schema():
    with pytest.raises(ValidationError, match="input_schema"):
        Capabilities(agent="a", input_schema={"type": "nope"})


def test_capabilities_reject_check_input_failing_schema():
    with pytest.raises(ValidationError, match="check_input fails input_schema"):
        Capabilities(agent="a", input_schema=SCHEMA, check_input={"question": "q"})


def test_capabilities_accept_valid_check_input():
    caps = Capabilities(
        agent="a", input_schema=SCHEMA, check_input={"question": "q", "source_type": "news"}
    )
    assert caps.check_input == {"question": "q", "source_type": "news"}


def test_answer_text_prefers_answer_then_canonical_json():
    assert answer_text("hi", {"b": 1}) == "hi"
    assert answer_text(None, {"b": 1, "a": "é"}) == '{"a": "é", "b": 1}'


def test_effective_input_schema_defaults_to_question():
    assert Capabilities(agent="a").effective_input_schema == DEFAULT_INPUT_SCHEMA
    assert Capabilities(agent="a", input_schema=SCHEMA).effective_input_schema == SCHEMA


def test_check_input_must_pass_default_schema():
    with pytest.raises(ValidationError, match="check_input fails input_schema"):
        Capabilities(agent="a", check_input={"text": "doc"})
    assert Capabilities(agent="a", check_input={"question": "q"}).check_input == {"question": "q"}


def test_run_conversation_requires_a_last_user_message():
    turn = RunConversation(
        session_id="s1",
        messages=[
            ConversationMessage(role="user", content="hi"),
            ConversationMessage(role="assistant", content="hello"),
            ConversationMessage(role="user", content="more"),
        ],
    )
    assert RunRequest(input={"question": "hi"}, conversation=turn).conversation == turn
    with pytest.raises(ValidationError, match="last message"):
        RunConversation(messages=[ConversationMessage(role="assistant", content="hello")])
    with pytest.raises(ValidationError):
        RunConversation(messages=[])
    assert (
        RunConversation(messages=[ConversationMessage(role="user", content="hi")]).session_id
        is None
    )


def test_run_created_session_id_is_optional():
    assert RunCreated(run_id="r1").session_id is None
    assert RunCreated(run_id="r1", session_id="s1").session_id == "s1"


def test_run_status_conversation_ended_defaults_false():
    assert RunStatus(status="completed", answer="a", model="m").conversation_ended is False
    ended = RunStatus(status="completed", answer="a", model="m", conversation_ended=True)
    assert ended.conversation_ended is True


def test_old_capabilities_parse_without_conversation():
    caps = Capabilities.model_validate({"agent": "old", "provides": {}, "accepts": {}})
    assert caps.accepts.conversation is False
    assert caps.provides.session_trajectory is False


def test_user_facing_tools_default_to_empty():
    provides = Capabilities.model_validate({"agent": "old"}).provides
    assert provides.user_input_tools == [] and provides.shown_content_tools == []


def test_user_facing_tools_are_declared_by_name():
    provides = Provides(user_input_tools=["ask_person"], shown_content_tools=["show_card"])
    assert provides.user_input_tools == ["ask_person"]
    assert provides.shown_content_tools == ["show_card"]


def test_a_tool_in_both_user_facing_lists_is_refused():
    with pytest.raises(ValidationError, match=r"\['ask_person'\] are in both"):
        Provides(user_input_tools=["ask_person"], shown_content_tools=["ask_person", "x"])


@pytest.mark.parametrize("field", ["user_input_tools", "shown_content_tools"])
def test_an_empty_user_facing_tool_name_is_refused(field):
    with pytest.raises(ValidationError, match="must not be empty or padded"):
        Provides(**{field: [" "]})


@pytest.mark.parametrize("name", [" ask_person", "ask_person "])
def test_a_padded_user_facing_tool_name_is_refused(name):
    with pytest.raises(ValidationError, match="padded"):
        Provides(user_input_tools=[name])


def test_a_user_facing_tool_named_twice_is_refused():
    with pytest.raises(ValidationError, match="more than once"):
        Provides(shown_content_tools=["show_card", "show_card"])


def test_run_metadata_carries_the_turn():
    assert RunMetadata(turn=2).turn == 2
    assert RunMetadata().turn is None


def test_conversation_messages_are_user_or_assistant():
    with pytest.raises(ValidationError):
        ConversationMessage(role="system", content="be brief")
