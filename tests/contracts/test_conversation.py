import pytest
from pydantic import ValidationError

from evalkit.contracts.cases import (
    Case,
    CaseSchemaError,
    content_hash,
    load_cases_from_yaml,
)
from evalkit.contracts.conversation import MAX_TURNS, ConversationSpec

GOLDEN_HISTORY = [
    {"role": "user", "content": "Hi, my order arrived broken."},
    {"role": "assistant", "content": "Sorry to hear that. What is the order number?"},
]


def conversation_case(spec: dict) -> Case:
    return Case.model_validate(
        {
            "id": "c",
            "input": {"question": "Hi"},
            "conversation": spec,
        }
    )


def test_scripted_and_golden_parse():
    scripted = ConversationSpec.model_validate(
        {"user": {"mode": "scripted", "turns": ["It is 123.", "Thanks."]}, "max_turns": 3}
    )
    assert scripted.user.turns == ["It is 123.", "Thanks."] and scripted.max_turns == 3
    golden = ConversationSpec.model_validate(
        {"user": {"mode": "golden"}, "history": GOLDEN_HISTORY}
    )
    assert [turn.role for turn in golden.history] == ["user", "assistant"]


@pytest.mark.parametrize("mode", ["simulated", "hybrid"])
def test_simulated_and_hybrid_are_not_supported_yet(mode):
    with pytest.raises(ValidationError, match="not supported yet"):
        ConversationSpec.model_validate({"user": {"mode": mode}})


@pytest.mark.parametrize(
    "history",
    [
        [],
        [GOLDEN_HISTORY[0]],
        [GOLDEN_HISTORY[1], GOLDEN_HISTORY[0]],
        [GOLDEN_HISTORY[0], GOLDEN_HISTORY[0], GOLDEN_HISTORY[1]],
    ],
)
def test_golden_history_must_alternate_from_user_and_end_with_assistant(history):
    with pytest.raises(ValidationError, match="history"):
        ConversationSpec.model_validate({"user": {"mode": "golden"}, "history": history})


def test_golden_rejects_turns_and_max_turns():
    with pytest.raises(ValidationError, match="conversation.user.turns"):
        ConversationSpec.model_validate(
            {"user": {"mode": "golden", "turns": ["x"]}, "history": GOLDEN_HISTORY}
        )
    with pytest.raises(ValidationError, match="max_turns"):
        ConversationSpec.model_validate(
            {"user": {"mode": "golden"}, "history": GOLDEN_HISTORY, "max_turns": 2}
        )


def test_scripted_rejects_history():
    with pytest.raises(ValidationError, match="golden"):
        ConversationSpec.model_validate({"user": {"mode": "scripted"}, "history": GOLDEN_HISTORY})


@pytest.mark.parametrize("max_turns", [0, MAX_TURNS + 1])
def test_max_turns_bounds(max_turns):
    with pytest.raises(ValidationError):
        ConversationSpec.model_validate({"user": {"mode": "scripted"}, "max_turns": max_turns})


def test_empty_text_is_refused():
    with pytest.raises(ValidationError):
        ConversationSpec.model_validate({"user": {"mode": "scripted", "turns": [""]}})
    with pytest.raises(ValidationError):
        ConversationSpec.model_validate(
            {
                "user": {"mode": "golden"},
                "history": [GOLDEN_HISTORY[0], {"role": "assistant", "content": ""}],
            }
        )


def test_unknown_keys_are_refused():
    with pytest.raises(ValidationError):
        ConversationSpec.model_validate({"user": {"mode": "scripted", "persona": "x"}})


def test_hash_changes_with_the_conversation_and_ignores_defaults():
    bare = Case(id="c", input={"question": "Hi"})
    scripted = conversation_case({"user": {"mode": "scripted", "turns": ["It is 123."]}})
    longer = conversation_case({"user": {"mode": "scripted", "turns": ["It is 123.", "Ok."]}})
    explicit_default = conversation_case({"user": {"mode": "scripted", "turns": []}})
    implicit_default = conversation_case({"user": {"mode": "scripted"}})
    assert len({content_hash(bare), content_hash(scripted), content_hash(longer)}) == 3
    assert content_hash(explicit_default) == content_hash(implicit_default)


def test_suite_max_turns_fills_scripted_cases_only(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        "defaults: {max_turns: 4}\n"
        "cases:\n"
        "- id: s\n  input: {question: q}\n  conversation: {user: {mode: scripted}}\n"
        "- id: t\n  input: {question: q}\n"
        "  conversation: {user: {mode: scripted}, max_turns: 2}\n"
        "- id: g\n  input: {question: q}\n"
        "  conversation:\n    user: {mode: golden}\n"
        "    history: [{role: user, content: a}, {role: assistant, content: b}]\n"
        "- id: plain\n  input: {question: q}\n"
    )
    cases, _ = load_cases_from_yaml(p)
    by_id = {case.id: case for case in cases}
    assert by_id["s"].conversation is not None and by_id["s"].conversation.max_turns == 4
    assert by_id["t"].conversation is not None and by_id["t"].conversation.max_turns == 2
    assert by_id["g"].conversation is not None and by_id["g"].conversation.max_turns is None
    assert by_id["plain"].conversation is None


def test_suite_max_response_time_skips_conversation_cases(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        "defaults: {max_response_time: 5}\n"
        "cases:\n"
        "- id: s\n  input: {question: q}\n  conversation: {user: {mode: scripted}}\n"
        "- id: plain\n  input: {question: q}\n"
    )
    cases, _ = load_cases_from_yaml(p)
    by_id = {case.id: case for case in cases}
    assert by_id["s"].evaluators.output.max_response_time is None
    assert by_id["plain"].evaluators.output.max_response_time is not None


def test_conversation_hash_golden_values():
    scripted = conversation_case(
        {"user": {"mode": "scripted", "turns": ["It is 123."]}, "max_turns": 2},
    )
    golden = conversation_case({"user": {"mode": "golden"}, "history": GOLDEN_HISTORY})
    assert content_hash(scripted) == "d9dff212ca25fadb"
    assert content_hash(golden) == "127e5796e4778abc"


def test_suite_max_turns_bounds(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        f"defaults: {{max_turns: {MAX_TURNS + 1}}}\ncases:\n- id: a\n  input: {{question: q}}\n"
    )
    with pytest.raises(CaseSchemaError):
        load_cases_from_yaml(p)
