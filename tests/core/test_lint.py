import hashlib

import pytest

from evalkit.contracts.cases import (
    Case,
    FixtureEntry,
    Overlay,
    TrajectoryRubrics,
    load_cases_from_yaml,
)
from evalkit.contracts.harness import DEFAULT_INPUT_SCHEMA
from evalkit.core.lint import fixture_findings, has_errors, lint


def make_case(**overrides) -> Case:
    data = {
        "id": "case-1",
        "tags": ["finance"],
        "input": {"question": "What was FY24 revenue as of 2024-06-30?"},
        "evaluators": {
            "output": {
                "answer_rubrics": {
                    "rubrics": [
                        {"rubric": "States FY24 revenue of $1.2B.", "type": "factual_retrieval"},
                        {"rubric": "Notes the YoY change.", "type": "analysis_interpretation"},
                    ]
                }
            }
        },
    }
    data.update(overrides)
    return Case.model_validate(data)


def run_lint(cases=None, overlays=None, known=None, other=None):
    return lint(
        cases or [],
        overlays or [],
        known_custom_evaluators=known or set(),
        other_cases=other,
    )


def codes(findings):
    return [f.code for f in findings]


def test_clean_case_no_findings():
    assert run_lint([make_case()]) == []


def test_dup_id():
    findings = run_lint([make_case(), make_case()])
    assert "E-DUP-ID" in codes(findings)


def test_jargon_leak():
    case = make_case(
        evaluators={
            "trajectory": {
                "trajectory_rubrics": {"rubrics": ["Calls mcp__acme__query_bonds to fetch data."]}
            }
        }
    )
    findings = run_lint([case])
    assert "W-JARGON" in codes(findings)
    assert not has_errors(findings)


def test_jargon_snake_call():
    case = make_case(
        evaluators={
            "trajectory": {"trajectory_rubrics": {"rubrics": ["Uses retrieve_passages(query)."]}}
        }
    )
    assert "W-JARGON" in codes(run_lint([case]))


def test_custom_unknown():
    case = make_case(evaluators={"custom": {"required_tool_calls": {"tools": ["x"]}}})
    findings = run_lint([case], known={"other"})
    assert "W-CUSTOM-UNKNOWN" in codes(findings)
    assert not has_errors(findings)
    assert run_lint([case], known={"required_tool_calls"}) == []


def test_reserved_tag():
    assert "E-RESERVED-TAG" in codes(run_lint([make_case(tags=["working:foo"])]))


def test_overlay_target_missing():
    overlay = Overlay.model_validate(
        {"extends": "nope", "agents": ["support-bot"], "evaluators": {"custom": {"x": {}}}}
    )
    findings = run_lint(overlays=[overlay], known={"x"}, other={"case-1": "finance"})
    assert [(f.code, f.message) for f in findings] == [
        ("E-OVERLAY-TARGET", "overlay extends a case id no other dataset in this workspace holds")
    ]


def test_overlay_ok():
    overlay = Overlay.model_validate(
        {"extends": "case-1", "agents": ["support-bot"], "evaluators": {"custom": {"x": {}}}}
    )
    assert run_lint(overlays=[overlay], known={"x"}, other={"case-1": "finance"}) == []


def test_w_undated():
    case = make_case(
        input={"question": "What is the revenue?"},
        evaluators={
            "output": {
                "answer_rubrics": {
                    "rubrics": [
                        {"rubric": "States revenue of $1.2 billion.", "type": "factual_retrieval"},
                        {"rubric": "Notes the trend.", "type": "analysis_interpretation"},
                    ]
                }
            }
        },
    )
    findings = run_lint([case])
    assert codes(findings) == ["W-UNDATED"]
    assert not has_errors(findings)


def test_w_thin_rubrics():
    case = make_case(
        evaluators={
            "output": {
                "answer_rubrics": {
                    "rubrics": [
                        {
                            "rubric": "States FY24 revenue of $1.2B as of 2024-06-30.",
                            "type": "factual_retrieval",
                        }
                    ]
                }
            }
        }
    )
    assert "W-THIN-RUBRICS" in codes(run_lint([case]))


def _fixture_case(case_id: str, *keys: str) -> Case:
    return Case.model_validate(
        {"id": case_id, "input": {"question": "q as of 2024-01-01"}, "fixtures": list(keys)}
    )


def _entry(key: str, data: bytes) -> FixtureEntry:
    return FixtureEntry(key=key, sha256=hashlib.sha256(data).hexdigest(), context="ctx")


def test_fixture_findings_unknown_key():
    findings = fixture_findings([_fixture_case("c1", "nope.pdf")], {})
    assert [(f.code, f.case_id) for f in findings] == [("E-FIXTURE-UNKNOWN-KEY", "c1")]


def test_fixture_findings_clean_and_unused():
    entries = {"doc.pdf": _entry("doc.pdf", b"v1"), "spare.pdf": _entry("spare.pdf", b"s")}
    findings = fixture_findings([_fixture_case("c1", "doc.pdf")], entries)
    assert [(f.severity, f.code, f.case_id) for f in findings] == [
        ("warning", "W-FIXTURE-UNUSED", "spare.pdf")
    ]
    assert fixture_findings([_fixture_case("c1", "doc.pdf")], entries, warn_unused=False) == []


def test_input_schema_errors_per_case():
    schema = {"type": "object", "required": ["source_type"]}
    findings = lint(
        [make_case(), make_case(id="case-2", input={"question": "q", "source_type": "news"})],
        [],
        known_custom_evaluators=set(),
        input_schema=schema,
    )
    hits = [f for f in findings if f.code == "E-INPUT-SCHEMA"]
    assert [(f.case_id, f.severity) for f in hits] == [("case-1", "error")]
    assert "source_type" in hits[0].message


def test_default_input_schema_requires_a_question():
    findings = lint(
        [make_case(), make_case(id="case-2", input={"text": "doc"})],
        [],
        known_custom_evaluators=set(),
        input_schema=DEFAULT_INPUT_SCHEMA,
    )
    hits = [f for f in findings if f.code == "E-INPUT-SCHEMA"]
    assert [f.case_id for f in hits] == ["case-2"]
    assert "'question' is a required property" in hits[0].message


def test_tool_names_in_tool_trajectory_evaluators_are_not_jargon():
    case = make_case(
        evaluators={
            "output": make_case().evaluators.output.model_dump(exclude_none=True),
            "trajectory": {
                "required_tools_called": {"tools": ["mcp__acme__get_bond_trades"]},
                "tool_trajectory_match": {
                    "expected": [{"name": "get_bond_trades", "args": {"isins": "INE831R07540"}}]
                },
            },
        }
    )
    assert run_lint([case]) == []


def test_overlay_with_only_tool_trajectory_evaluators_lints_clean():
    overlay = Overlay.model_validate(
        {
            "extends": "case-1",
            "agents": ["support-bot"],
            "evaluators": {"trajectory": {"required_tools_called": {"tools": ["get_news"]}}},
        }
    )
    assert run_lint(overlays=[overlay], other={"case-1": "finance"}) == []


def chat_case(conversation: dict | None = None, **overrides) -> Case:
    conversation = conversation or {
        "user": {"mode": "scripted", "turns": ["It is 123."]},
        "max_turns": 2,
    }
    simulated = conversation["user"]["mode"] in ("simulated", "hybrid")
    scored: dict = {"conversation": {"simulator_fidelity": {}}} if simulated else {}
    if conversation.get("success_condition") or conversation.get("expect"):
        scored["trajectory"] = {"trajectory_rubrics": {"rubrics": ["Greets the user."]}}
    data = {
        "id": "chat-1",
        "input": {"question": "Hi, my order arrived broken."},
        "conversation": conversation,
        "evaluators": scored,
    }
    data.update(overrides)
    return Case.model_validate(data)


def test_a_clean_conversation_case_has_no_findings():
    assert run_lint([chat_case()]) == []


def test_existing_cases_get_no_conversation_findings():
    assert not [f for f in run_lint([make_case()]) if "CONVERSATION" in f.code]


def test_conversation_needs_a_question():
    findings = run_lint([chat_case(input={"prompt": "Hi"})])
    assert "E-CONVERSATION-QUESTION" in codes(findings) and has_errors(findings)


@pytest.mark.parametrize("question", [None, "", "   ", 42])
def test_conversation_needs_a_text_question(question):
    findings = run_lint([chat_case(input={"question": question})])
    assert "E-CONVERSATION-QUESTION" in codes(findings)


def test_conversation_refuses_turns_in_the_input_but_not_other_keys():
    findings = run_lint([chat_case(input={"question": "Hi", "turns": ["a"]})])
    assert "E-CONVERSATION-INPUT-TURNS" in codes(findings)
    assert run_lint([chat_case(input={"question": "Hi", "messages": []})]) == []


def test_conversation_evaluators_need_a_conversation():
    case = make_case(evaluators={"conversation": {"simulator_fidelity": {}}})
    assert codes(run_lint([case])) == ["E-CONVERSATION-EVALUATORS"]


def test_conversation_refuses_max_response_time():
    case = chat_case(evaluators={"output": {"max_response_time": {"max_seconds": 30}}})
    assert codes(run_lint([case])) == ["E-CONVERSATION-MAX-RESPONSE-TIME"]


def test_a_one_turn_script_warns():
    findings = run_lint([chat_case({"user": {"mode": "scripted"}})])
    assert codes(findings) == ["W-CONVERSATION-ONE-TURN"] and not has_errors(findings)


def test_a_script_cut_short_by_max_turns_warns():
    spec = {"user": {"mode": "scripted", "turns": ["a", "b"]}, "max_turns": 2}
    assert codes(run_lint([chat_case(spec)])) == ["W-CONVERSATION-TRUNCATED"]


def test_a_suite_max_turns_that_cuts_a_script_warns(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        "defaults: {max_turns: 2}\ncases:\n- id: s\n  input: {question: q}\n"
        "  conversation: {user: {mode: scripted, turns: [a, b]}}\n"
    )
    cases, _ = load_cases_from_yaml(p)
    assert codes(run_lint(cases)) == ["W-CONVERSATION-TRUNCATED"]


def test_jargon_in_golden_history_is_flagged():
    spec = {
        "user": {"mode": "golden"},
        "history": [
            {"role": "user", "content": "run get_order(123) please"},
            {"role": "assistant", "content": "done via get_order(123)"},
        ],
    }
    assert codes(run_lint([chat_case(spec)])) == ["W-JARGON"]


def test_jargon_in_scripted_turns_is_flagged():
    case = chat_case(
        {"user": {"mode": "scripted", "turns": ["call get_order(123)"]}, "max_turns": 2}
    )
    assert codes(run_lint([case])) == ["W-JARGON"]


def test_jargon_in_simulated_scenario_is_flagged():
    spec = {
        "user": {
            "mode": "simulated",
            "persona": "knows get_order(123)",
            "goal": "get a refund",
            "known": {"order": "call mcp__orders"},
            "constraints": ["uses get_order(1)"],
        },
        "max_turns": 4,
        "success_condition": "refund offered",
    }
    findings = run_lint([chat_case(spec)])
    assert codes(findings) == ["W-JARGON", "W-JARGON", "W-JARGON"]


@pytest.mark.parametrize(
    "user",
    [
        {"mode": "simulated", "goal": "refund"},
        {"mode": "hybrid", "turns": ["Hi"], "goal": "refund"},
    ],
)
def test_simulated_without_success_condition_warns(user):
    assert codes(run_lint([chat_case({"user": user, "max_turns": 4})])) == ["W-SIM-NO-STOP"]


def test_simulated_without_simulator_fidelity_warns():
    spec = {
        "user": {"mode": "simulated", "goal": "refund"},
        "max_turns": 4,
        "success_condition": "a refund is offered",
    }
    rubrics = {"trajectory_rubrics": {"rubrics": ["Offers a refund."]}}
    case = chat_case(spec, evaluators={"trajectory": rubrics})
    assert codes(run_lint([case])) == ["W-SIM-NO-FIDELITY"]


def test_a_goal_no_evaluator_scores_warns():
    spec = {
        "user": {"mode": "scripted", "turns": ["It is 123."]},
        "expect": {1: "asks for the order number"},
    }
    [finding] = run_lint([chat_case(spec, evaluators={})])
    assert finding.code == "W-CONVERSATION-GOAL-UNSCORED"
    assert "conversation.expect only ends" in finding.message


def test_importance_without_a_conversation_warns():
    rubrics = [{"rubric": "Finds the price.", "importance": "critical"}]
    case = make_case()
    case.evaluators.trajectory.trajectory_rubrics = TrajectoryRubrics(rubrics=rubrics)
    assert "W-IMPORTANCE-ONE-TURN" in codes(run_lint([case]))


def test_simulated_with_success_condition_does_not_warn():
    spec = {
        "user": {"mode": "simulated", "goal": "refund"},
        "max_turns": 4,
        "success_condition": "a refund is offered",
    }
    assert codes(run_lint([chat_case(spec)])) == []


@pytest.mark.parametrize(
    ("spec", "warns"),
    [
        ({"user": {"mode": "scripted", "turns": ["a"]}, "expect": {2: "x"}}, True),
        (
            {"user": {"mode": "scripted", "turns": ["a", "b"]}, "max_turns": 2, "expect": {2: "x"}},
            True,
        ),
        ({"user": {"mode": "scripted", "turns": ["a"]}, "expect": {1: "x", 2: "y"}}, False),
        ({"user": {"mode": "scripted", "turns": ["a"]}}, False),
        (
            {
                "user": {"mode": "hybrid", "goal": "g", "turns": ["a"]},
                "max_turns": 4,
                "success_condition": "done",
                "expect": {2: "x"},
            },
            False,
        ),
    ],
)
def test_expect_only_on_the_last_turn_warns(spec, warns):
    found = codes(run_lint([chat_case(spec)]))
    assert ("W-CONVERSATION-EXPECT-LAST-TURN" in found) is warns
