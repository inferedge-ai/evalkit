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


SCENARIO = {
    "persona": "A busy shop owner.",
    "goal": "Get a refund for order 123.",
    "known": {"order_number": "123"},
    "unknown": ["the courier's name"],
    "constraints": ["never shares a card number"],
    "difficulty": "hard",
}


def test_simulated_and_hybrid_parse():
    simulated = ConversationSpec.model_validate(
        {"user": {"mode": "simulated", **SCENARIO}, "max_turns": 6, "success_condition": "refund"}
    )
    assert simulated.user.known == {"order_number": "123"}
    assert simulated.user.difficulty == "hard" and simulated.success_condition == "refund"
    hybrid = ConversationSpec.model_validate(
        {"user": {"mode": "hybrid", "goal": "g", "turns": ["It is 123."]}, "max_turns": 3}
    )
    assert hybrid.user.turns == ["It is 123."] and hybrid.user.difficulty == "normal"


@pytest.mark.parametrize("mode", ["simulated", "hybrid"])
def test_simulated_needs_goal(mode):
    with pytest.raises(ValidationError, match="conversation.user.goal"):
        ConversationSpec.model_validate({"user": {"mode": mode, "turns": ["x"]}, "max_turns": 5})


def test_simulated_takes_no_turns():
    with pytest.raises(ValidationError, match="use hybrid mode"):
        ConversationSpec.model_validate(
            {"user": {"mode": "simulated", "goal": "g", "turns": ["x"]}, "max_turns": 5}
        )


def test_hybrid_needs_turns_and_goal():
    with pytest.raises(ValidationError, match="hybrid mode needs conversation.user.turns"):
        ConversationSpec.model_validate({"user": {"mode": "hybrid", "goal": "g"}, "max_turns": 5})


@pytest.mark.parametrize("max_turns", [1, 3])
def test_hybrid_turns_below_max_turns(max_turns):
    with pytest.raises(ValidationError, match="leaves no turn for the simulated user"):
        ConversationSpec.model_validate(
            {"user": {"mode": "hybrid", "goal": "g", "turns": ["a", "b"]}, "max_turns": max_turns}
        )


@pytest.mark.parametrize("field", list(SCENARIO))
def test_scripted_rejects_scenario_fields(field):
    with pytest.raises(ValidationError, match=f"conversation.user.{field}"):
        ConversationSpec.model_validate(
            {"user": {"mode": "scripted", field: SCENARIO[field]}, "max_turns": 2}
        )


def test_scripted_rejects_success_condition():
    with pytest.raises(ValidationError, match="success_condition"):
        ConversationSpec.model_validate({"user": {"mode": "scripted"}, "success_condition": "x"})


def test_golden_rejects_success_condition():
    with pytest.raises(ValidationError, match="success_condition"):
        ConversationSpec.model_validate(
            {"user": {"mode": "golden"}, "history": GOLDEN_HISTORY, "success_condition": "x"}
        )


def test_golden_rejects_persona():
    with pytest.raises(ValidationError, match="conversation.user.persona"):
        ConversationSpec.model_validate(
            {"user": {"mode": "golden", "persona": "p"}, "history": GOLDEN_HISTORY}
        )


@pytest.mark.parametrize("key", ["Order", "1st", "order-number", ""])
def test_known_keys_are_snake_case(key):
    with pytest.raises(ValidationError):
        ConversationSpec.model_validate(
            {"user": {"mode": "simulated", "goal": "g", "known": {key: "x"}}, "max_turns": 2}
        )


def test_scripted_hash_unchanged():
    case = Case.model_validate(
        {
            "id": "c",
            "input": {"question": "Hi"},
            "conversation": {"user": {"mode": "scripted", "turns": ["It is 123."]}, "max_turns": 3},
        }
    )
    assert content_hash(case) == "290c1f6fa942a059"


def test_scenario_fields_change_the_hash():
    base = {"user": {"mode": "simulated", "goal": "g"}, "max_turns": 4}
    harder = {"user": {"mode": "simulated", "goal": "g", "difficulty": "hard"}, "max_turns": 4}
    assert content_hash(conversation_case(base)) != content_hash(conversation_case(harder))


def test_simulated_case_needs_max_turns_after_suite_defaults(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        "cases:\n"
        "- id: s\n  input: {question: q}\n"
        "  conversation: {user: {mode: simulated, goal: g}}\n"
    )
    with pytest.raises(CaseSchemaError, match="simulated mode needs max_turns"):
        load_cases_from_yaml(p)


def test_suite_max_turns_fills_simulated_cases(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        "defaults: {max_turns: 6}\n"
        "cases:\n"
        "- id: s\n  input: {question: q}\n"
        "  conversation: {user: {mode: simulated, goal: g}}\n"
    )
    cases, _ = load_cases_from_yaml(p)
    assert cases[0].conversation is not None and cases[0].conversation.max_turns == 6


def test_suite_max_turns_must_leave_room_for_hybrid(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        "defaults: {max_turns: 2}\n"
        "cases:\n"
        "- id: h\n  input: {question: q}\n"
        "  conversation: {user: {mode: hybrid, goal: g, turns: [a]}}\n"
    )
    with pytest.raises(CaseSchemaError, match="case 'h'.*leaves no turn"):
        load_cases_from_yaml(p)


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


def test_simulated_rejects_history():
    with pytest.raises(ValidationError, match="history"):
        ConversationSpec.model_validate(
            {
                "user": {"mode": "simulated", "goal": "refund"},
                "history": GOLDEN_HISTORY,
                "max_turns": 4,
            }
        )


@pytest.mark.parametrize(
    "spec",
    [
        {"user": {"mode": "simulated", **SCENARIO}, "max_turns": 6, "success_condition": "done"},
        {"user": {"mode": "hybrid", "turns": ["Hi"], "goal": "refund"}, "max_turns": 4},
    ],
)
def test_simulated_specs_roundtrip_without_defaults(spec):
    parsed = ConversationSpec.model_validate(spec)
    dumped = parsed.model_dump(mode="json", exclude_defaults=True)
    assert ConversationSpec.model_validate(dumped) == parsed


@pytest.mark.parametrize("field", ["goal", "persona", "success_condition"])
def test_scenario_text_must_not_be_blank(field):
    spec: dict = {"user": {"mode": "simulated", "goal": "refund"}, "max_turns": 4}
    if field == "success_condition":
        spec[field] = "   "
    else:
        spec["user"][field] = "   "
    with pytest.raises(ValidationError):
        ConversationSpec.model_validate(spec)


SCRIPTED = {"user": {"mode": "scripted", "turns": ["It is 123.", "Thanks"]}, "max_turns": 3}


def test_stop_checks_parse_on_scripted_cases():
    spec = ConversationSpec.model_validate(
        {**SCRIPTED, "stop_on_stuck": True, "expect": {2: "The agent finds order 123"}}
    )
    assert spec.stop_on_stuck and spec.expect == {2: "The agent finds order 123"}


@pytest.mark.parametrize("extra", [{"stop_on_stuck": True}, {"expect": {1: "Asks for the order"}}])
def test_golden_rejects_stop_on_stuck_and_expect(extra):
    with pytest.raises(ValidationError, match="golden mode generates one reply"):
        ConversationSpec.model_validate(
            {"user": {"mode": "golden"}, "history": GOLDEN_HISTORY, **extra}
        )


@pytest.mark.parametrize(
    ("spec", "turn"),
    [
        (SCRIPTED, 4),
        ({"user": {"mode": "simulated", "goal": "g"}, "max_turns": 4}, 2),
        ({"user": {"mode": "hybrid", "goal": "g", "turns": ["a"]}, "max_turns": 4}, 3),
    ],
)
def test_expect_key_outside_script_rejected(spec, turn):
    with pytest.raises(ValidationError, match=f"names user message {turn}"):
        ConversationSpec.model_validate({**spec, "expect": {turn: "x"}})


def test_expect_keys_start_at_one():
    with pytest.raises(ValidationError):
        ConversationSpec.model_validate({**SCRIPTED, "expect": {0: "x"}})


def test_expect_on_a_hybrid_script_parses():
    spec = {"user": {"mode": "hybrid", "goal": "g", "turns": ["a"]}, "max_turns": 4}
    assert ConversationSpec.model_validate({**spec, "expect": {2: "x"}}).expect == {2: "x"}


def test_stop_checks_change_the_hash_and_roundtrip():
    checked = {**SCRIPTED, "stop_on_stuck": True, "expect": {2: "Finds the order"}}
    assert content_hash(conversation_case(checked)) != content_hash(conversation_case(SCRIPTED))
    parsed = ConversationSpec.model_validate(checked)
    dumped = parsed.model_dump(mode="json", exclude_defaults=True)
    assert ConversationSpec.model_validate(dumped) == parsed


def test_expect_from_yaml_keys(tmp_path):
    (tmp_path / "c.yaml").write_text(
        "id: c\ninput: {question: Hi}\nconversation:\n  user: {mode: scripted, turns: [a]}\n"
        "  expect:\n    2: Finds the order\n",
        encoding="utf-8",
    )
    [case], _ = load_cases_from_yaml(tmp_path / "c.yaml")
    assert case.conversation is not None and case.conversation.expect == {2: "Finds the order"}


def test_expect_key_past_max_turns_rejected():
    with pytest.raises(ValidationError, match="names user message 3"):
        ConversationSpec.model_validate({**SCRIPTED, "max_turns": 2, "expect": {3: "x"}})


def test_expect_key_past_suite_max_turns_rejected(tmp_path):
    (tmp_path / "c.yaml").write_text(
        "defaults: {max_turns: 2}\ncases:\n- id: c\n  input: {question: Hi}\n"
        "  conversation:\n    user: {mode: scripted, turns: [a, b]}\n    expect: {3: x}\n",
        encoding="utf-8",
    )
    with pytest.raises(CaseSchemaError, match="names user message 3"):
        load_cases_from_yaml(tmp_path / "c.yaml")
