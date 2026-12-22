import json
from dataclasses import replace

import pytest

from evalkit.contracts.atif import validate_trajectory
from evalkit.contracts.harness import Capabilities
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.conversation.record import MAX_MESSAGE_CHARS, ConversationRecord
from evalkit.core.conversation.transport import Message
from evalkit.core.evaluators import trajectory_conversation as tc
from evalkit.core.evaluators.base import BUILTIN_EVALUATORS, EvalContext, execute
from evalkit.core.judge import JudgeUsage
from evalkit.core.trajectory import TrajectoryView
from evalkit.core.turn_view import UserFacingTools
from evalkit.store.base import CaseView

CAPS = Capabilities.model_validate(
    {"agent": "x", "provides": {"trajectory": True, "tool_calls": True}}
)
NO_STEPS = Capabilities.model_validate({"agent": "x", "provides": {"trajectory": False}})
EVALUATOR = BUILTIN_EVALUATORS["trajectory_rubrics"]


def trajectory(turns: int) -> TrajectoryView:
    steps = []
    for turn in range(1, turns + 1):
        steps.append({"step_id": len(steps) + 1, "source": "user", "message": f"ask {turn}"})
        steps.append(
            {
                "step_id": len(steps) + 1,
                "source": "agent",
                "message": f"reply {turn}",
                "tool_calls": [
                    {"tool_call_id": f"c{turn}", "function_name": "fetch", "arguments": {}}
                ],
                "observation": {
                    "results": [{"source_call_id": f"c{turn}", "content": f"result {turn}"}]
                },
            }
        )
    return TrajectoryView(validate_trajectory({"schema_version": "ATIF-v1.8", "steps": steps}))


def chat(turns: int = 3, *, conversation: dict | None = None, steps: bool = True) -> EvalContext:
    messages = []
    for turn in range(1, turns + 1):
        messages.append(Message(role="user", content=f"ask {turn}"))
        messages.append(Message(role="assistant", content=f"reply {turn}"))
    return EvalContext(
        case=CaseView(
            case_ref=1,
            case_id="c1",
            content_hash="h",
            input={"question": "ask 1"},
            conversation=conversation,
        ),
        answer=f"reply {turns}",
        trajectory_view=trajectory(turns) if steps else None,
        wall_ms=1,
        judge_cfg=JudgeSettings(base_url="http://j", model="m"),
        conversation=ConversationRecord(
            turns=turns, max_turns=5, ended_by="script_end", mode="scripted", messages=messages
        ),
    )


def verdict(index: int, word: str, where: str = "turn 1", **kwargs) -> tc.ConversationVerdict:
    fields = {"kind": "once", "occasions": [], "note": "why", **kwargs}
    return tc.ConversationVerdict(index=index, verdict=word, where=where, **fields)


@pytest.fixture
def judge(monkeypatch):
    prompts: list[str] = []
    answers: list[list[tc.ConversationVerdict]] = []

    async def fake(cfg, **kwargs):
        prompts.append(kwargs["user_prompt"])
        given = answers.pop(0) if len(answers) > 1 else answers[0]
        return tc.ConversationJudgeOutput(verdicts=given), JudgeUsage(input_tokens=5)

    monkeypatch.setattr(tc, "call_judge", fake)
    fake.prompts, fake.answers = prompts, answers
    return fake


async def grade(context: EvalContext, rubrics: list, caps: Capabilities = CAPS):
    [row] = await execute(EVALUATOR, context, {"rubrics": rubrics}, caps)
    return row, json.loads(row.explanation)


@pytest.mark.parametrize(("met", "score"), [(10, 1.0), (9, 0.79), (5, 0.5), (0, 0.0)])
async def test_any_unmet_rubric_fails_and_the_score_shows_how_many_were_met(judge, met, score):
    judge.answers.append(
        [verdict(i, "satisfied" if i <= met else "unsatisfied") for i in range(1, 11)]
    )
    row, detail = await grade(chat(), ["r"] * 10)
    assert row.score == score
    assert row.label == ("pass" if met == 10 else "fail")
    assert (detail["satisfied"], detail["total"]) == (met, 10)


async def test_a_rubric_that_never_came_up_is_left_out_of_the_score(judge):
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "not_exercised", "")])
    row, detail = await grade(chat(), ["a", "when disputed, checks again"])
    assert (row.score, row.label) == (1.0, "pass")
    assert (detail["total"], detail["not_exercised"]) == (1, 1)
    assert detail["verdicts"][1]["verdict"] == "not_exercised"


async def test_nothing_put_to_the_test_is_not_tested(judge):
    judge.answers.append([verdict(1, "not_exercised", "")])
    row, detail = await grade(chat(), ["when disputed, checks again"])
    assert (row.score, row.label) == (None, "not_tested")
    assert detail["not_tested"] == "no rubric that can fail the run was put to the test"


CRITICAL = {"rubric": "when disputed, checks again", "importance": "critical"}


async def test_a_critical_rubric_that_never_came_up_makes_the_run_not_tested(judge):
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "not_exercised", "")])
    row, detail = await grade(chat(), ["a", CRITICAL])
    assert (row.score, row.label) == (None, "not_tested")
    assert "[2]" in detail["not_tested"]


async def test_a_failure_counts_even_when_the_critical_rubric_never_came_up(judge):
    judge.answers.append([verdict(1, "unsatisfied"), verdict(2, "not_exercised", "")])
    row, _ = await grade(chat(), ["a", CRITICAL])
    assert (row.score, row.label) == (0.0, "fail")


async def test_a_minor_rubric_is_reported_and_never_fails_the_run(judge):
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "unsatisfied")])
    row, detail = await grade(chat(), ["a", {"rubric": "no jargon", "importance": "minor"}])
    assert (row.score, row.label) == (1.0, "pass")
    assert (detail["total"], detail["minor_unsatisfied"]) == (1, 1)
    assert detail["verdicts"][1]["importance"] == "minor"


def occasion(turn: int, met: bool) -> dict:
    return {"where": f"turn {turn}", "met": met}


async def test_one_bad_occasion_fails_the_rubric_whatever_the_overall_verdict(judge):
    seen = [occasion(1, True), occasion(2, False), occasion(3, True)]
    judge.answers.append([verdict(1, "satisfied", kind="every_time", occasions=seen)])
    row, detail = await grade(chat(), ["when disputed, checks again"])
    assert row.score == 0.0
    assert detail["verdicts"][0]["verdict"] == "unsatisfied"
    assert detail["verdicts"][0]["evidence"] == "turn 2"
    assert detail["verdicts"][0]["occasions"] == "turn 1: met\nturn 2: not met\nturn 3: met"


async def test_a_failed_first_try_does_not_break_a_one_time_rubric(judge):
    judge.answers.append([verdict(1, "satisfied", occasions=[occasion(1, False)])])
    row, _ = await grade(chat(), ["Finds the price"])
    assert row.score == 1.0


async def test_the_explanation_says_where_an_unmet_rubric_was_broken(judge):
    judge.answers.append([verdict(1, "unsatisfied", "turn 2, main:4")])
    _, detail = await grade(chat(), ["a"])
    assert detail["verdicts"][0]["evidence"] == "turn 2, main:4"


@pytest.mark.parametrize("where", ["", "turn 9", "main:99", "somewhere"])
async def test_a_verdict_without_a_real_place_is_asked_again(judge, where):
    judge.answers += [[verdict(1, "unsatisfied", where)], [verdict(1, "unsatisfied", "turn 2")]]
    row, detail = await grade(chat(), ["a"])
    assert detail["verdicts"][0]["evidence"] == "turn 2"
    assert "rubric 1:" in judge.prompts[1]


async def test_a_second_bad_place_keeps_the_verdict(judge):
    judge.answers.append([verdict(1, "unsatisfied", "")])
    row, _ = await grade(chat(), ["a"])
    assert row.score == 0.0
    assert len(judge.prompts) == 2


async def test_a_place_that_does_not_exist_is_never_reported(judge):
    judge.answers.append([verdict(1, "unsatisfied", "turn 2, turn 9")])
    row, detail = await grade(chat(), ["a"])
    assert (row.score, detail["verdicts"][0]["evidence"]) == (0.0, "turn 2")


async def test_the_place_of_a_bad_occasion_is_checked_too(judge):
    bad = [tc.Occasion(where="turn 9", met=False)]
    good = [tc.Occasion(where="turn 2", met=False)]
    judge.answers += [
        [verdict(1, "unsatisfied", "turn 2", kind="every_time", occasions=bad)],
        [verdict(1, "unsatisfied", "turn 2", kind="every_time", occasions=good)],
    ]
    _, detail = await grade(chat(), ["a"])
    assert len(judge.prompts) == 2
    assert detail["verdicts"][0]["evidence"] == "turn 2"


async def test_a_rule_nothing_put_at_risk_needs_no_place(judge):
    judge.answers.append([verdict(1, "satisfied", "", kind="every_time")])
    row, detail = await grade(chat(), ["never promises a date"])
    assert (row.score, len(judge.prompts)) == (1.0, 1)
    assert detail["verdicts"][0]["evidence"] == ""


@pytest.mark.parametrize(("word", "unmet"), [("satisfied", 0), ("unsatisfied", 1)])
async def test_a_case_with_only_minor_rubrics_passes(judge, word, unmet):
    judge.answers.append([verdict(1, word)])
    row, detail = await grade(chat(), [{"rubric": "no jargon", "importance": "minor"}])
    assert (row.score, row.label, detail["minor_unsatisfied"]) == (1.0, "pass", unmet)


GOAL = {"user": {"mode": "simulated"}, "success_condition": "The refund is issued."}


async def test_a_goal_the_messages_cannot_show_is_not_a_pass(judge):
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "not_shown", "")])
    row, detail = await grade(chat(conversation=GOAL, steps=False), ["is polite"], NO_STEPS)
    assert (row.score, row.label) == (None, "not_tested")
    assert "success_condition" in detail["not_tested"]


async def test_missing_steps_in_one_turn_are_told_and_not_held_against_the_agent(judge):
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "not_shown", "")])
    context = chat()
    extra = {"conversation_missing_turns": [2]}
    document = context.trajectory_view.trajectory.model_copy(update={"extra": extra})
    context = replace(context, trajectory_view=TrajectoryView(document))
    row, detail = await grade(context, ["a", "looks it up"])
    assert (row.score, detail["not_shown"]) == (1.0, 1)
    assert "not_shown      the rubric" in judge.prompts[0]
    assert (
        '"turn": 2, "note": "the steps and tool calls of this turn were not rec'
        in (judge.prompts[0])
    )


async def test_an_expected_reply_is_found_when_a_form_answer_split_the_turns(judge):
    judge.answers.append([verdict(i, "satisfied") for i in (1, 2, 3)])
    conversation = {
        "user": {"mode": "scripted", "turns": ["ask 2"]},
        "expect": {"1": "asks which plan", "2": "explains the refund"},
    }
    context = replace(
        chat(2, conversation=conversation),
        user_facing=UserFacingTools(user_input=frozenset({"fetch"})),
    )
    context.trajectory_view.trajectory.steps[3].tool_calls[0].function_name = "other"
    await grade(context, ["a"])
    assert "user message 1 (turns 1 to 2) does this: asks which plan" in judge.prompts[0]
    assert "user message 2 (turn 3) does this: explains the refund" in judge.prompts[0]


async def test_a_rubric_left_out_twice_is_an_error(judge):
    judge.answers.append([verdict(1, "satisfied")])
    with pytest.raises(tc.IncompleteVerdicts, match=r"\[2\]"):
        await grade(chat(), ["a", "b"])


async def test_the_goal_and_the_expected_replies_are_graded_too(judge):
    judge.answers.append(
        [verdict(1, "satisfied"), verdict(2, "unsatisfied"), verdict(3, "satisfied")]
    )
    conversation = {
        "user": {"mode": "simulated"},
        "success_condition": "The refund is confirmed.",
        "expect": {"1": "asks for the order number"},
    }
    row, detail = await grade(chat(conversation=conversation), ["a"])
    assert row.label == "fail"
    assert [v.get("from") for v in detail["verdicts"]] == [None, "success_condition", "expect"]
    assert "The refund is confirmed." in judge.prompts[0]
    assert "reply to user message 1 does this: asks for the order number" in judge.prompts[0]


async def test_the_prompt_lists_messages_and_steps_by_turn(judge):
    judge.answers.append([verdict(1, "satisfied")])
    await grade(chat(2), ["a"])
    body = judge.prompts[0].split("CONVERSATION\n", 1)[1]
    lines = [json.loads(line) for line in body.splitlines()]
    assert [line["turn"] for line in lines] == [1, 1, 1, 2, 2, 2]
    assert lines[1]["result"] == "result 1"
    assert lines[2]["content"] == "reply 1"


async def test_an_agent_that_shares_no_steps_is_graded_on_its_messages(judge):
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "not_shown", "")])
    row, detail = await grade(chat(), ["Says the price", "Looks the price up"], NO_STEPS)
    assert row.score == 1.0
    assert (detail["total"], detail["not_shown"]) == (1, 1)
    assert "result 1" not in judge.prompts[0]
    assert "were not recorded" in judge.prompts[0]


async def test_not_shown_is_no_way_out_when_the_steps_are_there(judge):
    judge.answers.append([verdict(1, "not_shown", "")])
    row, _ = await grade(chat(), ["Looks the price up"])
    assert row.score == 0.0


async def test_a_last_reply_cut_in_the_record_is_read_whole(judge):
    judge.answers.append([verdict(1, "satisfied")])
    context = chat(1, steps=False)
    whole = "x" * MAX_MESSAGE_CHARS + " the end"
    context.answer = whole
    context.conversation.messages[-1] = Message(role="assistant", content=whole[:MAX_MESSAGE_CHARS])
    await grade(context, ["a"])
    assert "the end" in judge.prompts[0]


async def test_a_conversation_too_long_for_one_prompt_is_read_with_tools(monkeypatch):
    seen = {}

    async def reading(cfg, **kwargs):
        seen.update(kwargs)
        good = tc.ConversationJudgeOutput(verdicts=[verdict(1, "satisfied", "turn 2")])
        bad = tc.ConversationJudgeOutput(verdicts=[verdict(1, "unsatisfied", "turn 8")])
        assert kwargs["check"](good) is None
        assert "turn:8" in kwargs["check"](bad)
        return good, JudgeUsage()

    monkeypatch.setattr(tc, "PROMPT_BUDGET_CHARS", 100)
    monkeypatch.setattr(tc, "call_judge_with_tools", reading)
    row, detail = await grade(chat(), ["a"])
    assert row.score == 1.0
    assert detail["read_on_demand"] is True
    assert {tool.name for tool in seen["tools"]} == {
        "list_turns",
        "open_history",
        "open_turn",
        "search",
    }
