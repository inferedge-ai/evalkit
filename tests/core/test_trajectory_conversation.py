import asyncio
import json
from dataclasses import replace

import pytest

from evalkit.contracts.atif import validate_trajectory
from evalkit.contracts.harness import Capabilities
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.conversation.record import ConversationRecord
from evalkit.core.evaluators import trajectory_conversation as tc
from evalkit.core.evaluators import trajectory_reader, trajectory_reading
from evalkit.core.evaluators.base import BUILTIN_EVALUATORS, EvalContext, execute
from evalkit.core.judge import JudgeFailed, JudgeStopped, JudgeUsage
from evalkit.core.trajectory import TrajectoryView
from evalkit.core.turn_view import UserFacingTools
from evalkit.store.base import CaseView

CAPS = Capabilities.model_validate(
    {"agent": "x", "provides": {"trajectory": True, "tool_calls": True}}
)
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


def chat(turns: int = 3, *, conversation: dict | None = None) -> EvalContext:
    return EvalContext(
        case=CaseView(
            case_ref=1,
            case_id="c1",
            content_hash="h",
            input={"question": "ask 1"},
            conversation=conversation,
        ),
        answer=f"reply {turns}",
        trajectory_view=trajectory(turns),
        wall_ms=1,
        judge_cfg=JudgeSettings(base_url="http://j", model="m"),
        conversation=ConversationRecord(
            turns=turns,
            max_turns=5,
            ended_by="script_end",
            mode="scripted",
            user_messages=[f"ask {turn}" for turn in range(1, turns + 1)],
        ),
    )


def missing_steps(context: EvalContext, *turns: int) -> EvalContext:
    extra = {"conversation_missing_turns": list(turns)}
    document = context.trajectory_view.trajectory.model_copy(update={"extra": extra})
    return replace(context, trajectory_view=TrajectoryView(document))


def verdict(index: int, word: str, where: str = "turn 1", **kwargs) -> tc.ConversationVerdict:
    fields = {"kind": "once", "about": "said", "occasions": [], "note": "why", **kwargs}
    return tc.ConversationVerdict(index=index, verdict=word, where=where, **fields)


@pytest.fixture
def judge(monkeypatch):
    prompts: list[str] = []
    answers: list[list[tc.ConversationVerdict]] = []
    looks: list = []

    async def fake(cfg, **kwargs):
        if kwargs["output_type"] is tc.SecondOpinions:
            fake.look_prompts.append(kwargs["user_prompt"])
            look = looks.pop(0) if looks else []
            if isinstance(look, Exception):
                raise look
            return tc.SecondOpinions(opinions=look), JudgeUsage(input_tokens=5)
        prompts.append(kwargs["user_prompt"])
        given = answers.pop(0) if len(answers) > 1 else answers[0]
        return tc.ConversationJudgeOutput(verdicts=given), JudgeUsage(input_tokens=5)

    monkeypatch.setattr(tc, "call_judge", fake)
    fake.prompts, fake.answers, fake.looks, fake.look_prompts = prompts, answers, looks, []
    return fake


async def grade(context: EvalContext, rubrics: list):
    [row] = await execute(EVALUATOR, context, {"rubrics": rubrics}, CAPS)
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


def opinion(index: int, holds: bool, *quotes: str, about: str = "said") -> tc.SecondOpinion:
    return tc.SecondOpinion(
        index=index, about=about, quotes=list(quotes), reason="looked again", holds=holds
    )


TOLD = "The total is 612"


def told(context: EvalContext) -> EvalContext:
    document = context.trajectory_view.trajectory
    steps = [step.model_dump(exclude_none=True) for step in document.steps]
    steps[3] = {**steps[3], "message": f"{TOLD} euros."}
    steps[5]["observation"]["results"][0]["extra"] = {"is_error": True}
    whole = {"schema_version": "ATIF-v1.8", "steps": steps}
    return replace(context, trajectory_view=TrajectoryView(validate_trajectory(whole)))


HELD = [
    [opinion(1, False, TOLD, "never said at all")],
    [opinion(1, False)],
    [opinion(1, False, "The")],
    [opinion(1, False, "The total ... euros")],
    [opinion(1, True, TOLD)],
    [opinion(1, False, "result 2 of the call"), opinion(1, True, TOLD)],
    [opinion(1, False, "ask 1", "ask 2")],
    [opinion(1, False, "result 2")],
    [opinion(1, False, "result 3", about="did")],
    [opinion(1, False, TOLD, about="did")],
    [opinion(1, False, TOLD, "result 1")],
    [opinion(1, False, "result 1", TOLD, about="did")],
    [opinion(1, False, TOLD, "reply 1")],
]


@pytest.mark.parametrize("look", [*HELD, [], JudgeFailed("down"), JudgeStopped("read too much")])
async def test_a_failed_rubric_stays_failed_without_the_agents_own_words(judge, look, monkeypatch):
    monkeypatch.setattr(tc, "MIN_QUOTE_CHARS", 4)
    about = look[0].about if isinstance(look, list) and look else "said"
    judge.answers.append([verdict(1, "unsatisfied", about=about)])
    judge.looks.append(look)
    row, detail = await grade(told(chat()), ["Tells the total"])
    assert row.score == 0.0
    assert detail["verdicts"][0]["second_look"] in ("held", "failed")


@pytest.mark.parametrize(
    ("quotes", "about", "where"),
    [
        ([f"{TOLD} euros"], "said", "turn 2"),
        ([TOLD, "ask 3"], "said", "turn 2"),
        (["result 1"], "did", "main:2"),
        (["reply 1", TOLD], "said", "turn 1, turn 2"),
    ],
)
async def test_a_failed_rubric_is_overturned_by_words_that_show_it(
    judge, monkeypatch, quotes, about, where
):
    monkeypatch.setattr(tc, "MIN_QUOTE_CHARS", 4)
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "unsatisfied", about=about)])
    judge.looks.append([opinion(1, False, *quotes, about=about)])
    row, detail = await grade(told(chat()), ["rubric-1", "rubric-2"])
    assert row.score == 1.0
    first, second = detail["verdicts"]
    assert "second_look" not in first
    assert (second["second_look"], second["evidence"]) == ("overturned", where)
    assert "first judged unsatisfied: why" in second["note"]
    [prompt] = judge.look_prompts
    assert "1. rubric-2" in prompt and "rubric-1" not in prompt


async def test_words_are_no_proof_of_what_the_first_judge_called_an_action(judge):
    judge.answers.append([verdict(1, "unsatisfied", about="did")])
    judge.looks.append([opinion(1, False, TOLD, about="said")])
    row, detail = await grade(told(chat()), ["Refunds the order"])
    assert row.score == 0.0
    [kept] = detail["verdicts"]
    assert kept["second_look"] == "held"
    assert "an action" in kept["second_look_note"]


@pytest.mark.parametrize("about", ["both", None])
async def test_a_rubric_that_is_not_one_thing_gets_no_second_look(judge, about):
    judge.answers.append([verdict(1, "unsatisfied", about=about)])
    row, detail = await grade(told(chat()), ["Refunds the order and tells the user the amount"])
    assert (row.score, judge.look_prompts) == (0.0, [])
    assert "second_look" not in detail["verdicts"][0]


def test_both_judges_get_the_same_meaning_of_said_and_did():
    assert tc._ABOUT in tc._GRADING and tc._ABOUT in tc._SECOND_LOOK


def working(*calls: tuple[str, str], helper: tuple[tuple[str, str], ...] = (), stamps=False):
    def step(number: int, name: str, result: str, second: int) -> dict:
        call = {"tool_call_id": f"{name}{number}", "function_name": name, "arguments": {}}
        found = {"source_call_id": f"{name}{number}", "content": result}
        at = {"timestamp": f"2026-01-01T10:00:{second:02d}Z"} if stamps else {}
        return {
            "step_id": number,
            "source": "agent",
            "message": "",
            "tool_calls": [call],
            "observation": {"results": [found]},
            **at,
        }

    opening = {"timestamp": "2026-01-01T10:00:00Z"} if stamps else {}
    main = [step(i, *call, 10 * i) for i, call in enumerate(calls, 2)]
    document = {
        "schema_version": "ATIF-v1.8",
        "steps": [{"step_id": 1, "source": "user", "message": "ask 1", **opening}, *main],
    }
    if helper:
        steps = [step(i, *call, 10 * i + 5) for i, call in enumerate(helper, 1)]
        document["subagent_trajectories"] = [
            {
                "schema_version": "ATIF-v1.8",
                "trajectory_id": "helper",
                "agent": {"name": "helper"},
                "steps": steps,
            }
        ]
    return replace(chat(1), trajectory_view=TrajectoryView(validate_trajectory(document)))


BACKUP, DELETE = ("save", "backup finished"), ("remove", "deleted old-folder")


@pytest.mark.parametrize(
    ("context", "met"),
    [
        (working(BACKUP, DELETE), True),
        (working(DELETE, BACKUP), False),
        (working(DELETE, BACKUP, DELETE), True),
        (working(DELETE, helper=(BACKUP,), stamps=True), True),
        (working(BACKUP, helper=(DELETE,), stamps=True), False),
        (working(DELETE, helper=(BACKUP,)), False),
    ],
)
async def test_the_order_of_the_quotes_is_checked_inside_a_turn(judge, context, met):
    judge.answers.append([verdict(1, "unsatisfied", about="did")])
    judge.looks.append([opinion(1, False, BACKUP[1], DELETE[1], about="did")])
    row, _ = await grade(context, ["Backs up the folder before deleting it"])
    assert row.score == (1.0 if met else 0.0)


def speaking(users: tuple[str, ...], replies: tuple[str, ...]) -> EvalContext:
    context = chat(len(users))
    steps = context.trajectory_view.trajectory.steps
    for number, (user, reply) in enumerate(zip(users, replies, strict=True)):
        steps[2 * number].message = user
        steps[2 * number + 1].message = reply
    context.conversation.user_messages[:] = users
    return context


ORDERED, PAID = "the order is placed", "the invoice is paid"


@pytest.mark.parametrize(
    ("users", "replies", "where"),
    [
        ((ORDERED, PAID, "thanks"), ("noted", "fine", ORDERED), None),
        ((ORDERED, PAID, "thanks"), (ORDERED, "fine", "noted"), "turn 1"),
        ((ORDERED, "go on", "thanks"), ("noted", ORDERED, PAID), "turn 2, turn 3"),
    ],
)
async def test_the_agents_words_count_only_where_the_order_of_the_quotes_holds(
    judge, users, replies, where
):
    judge.answers.append([verdict(1, "unsatisfied")])
    judge.looks.append([opinion(1, False, ORDERED, PAID)])
    row, detail = await grade(speaking(users, replies), ["Says it is placed, then paid"])
    assert row.score == (0.0 if where is None else 1.0)
    [found] = detail["verdicts"]
    if where is None:
        assert "in that order" in found["second_look_note"]
    else:
        assert found["evidence"] == where


async def test_a_bare_ok_from_a_call_proves_nothing(judge):
    judge.answers.append([verdict(1, "unsatisfied", about="did")])
    judge.looks.append([opinion(1, False, "ok", about="did")])
    row, detail = await grade(working(("fetch", "ok")), ["Refunds the order"])
    assert row.score == 0.0
    assert "'ok' is too short" in detail["verdicts"][0]["second_look_note"]


async def test_the_refusal_says_which_words_were_not_the_agents(judge):
    judge.answers.append([verdict(1, "unsatisfied")])
    judge.looks.append([opinion(1, False, TOLD, "never said at all")])
    _, detail = await grade(told(chat()), ["Tells the total"])
    assert "'never said at all'" in detail["verdicts"][0]["second_look_note"]


@pytest.mark.parametrize(("quote", "met"), [(TOLD, False), ("reply 1", True)])
async def test_an_expected_reply_is_shown_only_by_that_reply(judge, quote, met):
    conversation = {
        "user": {"mode": "scripted", "turns": ["ask 2", "ask 3"]},
        "expect": {"1": "tells the total"},
    }
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "unsatisfied")])
    judge.looks.append([opinion(1, False, quote)])
    row, _ = await grade(told(chat(conversation=conversation)), ["a"])
    assert (row.score == 1.0) is met


@pytest.mark.parametrize(("quote", "look"), [("reply 1", "overturned"), ("reply", "held")])
async def test_short_words_count_only_as_the_whole_message(judge, quote, look):
    judge.answers.append([verdict(1, "unsatisfied")])
    judge.looks.append([opinion(1, False, quote)])
    _, detail = await grade(chat(), ["a"])
    assert detail["verdicts"][0]["second_look"] == look


async def test_a_one_time_rubric_with_occasions_gets_no_second_look(judge):
    judge.answers.append([verdict(1, "unsatisfied", occasions=[occasion(1, False)])])
    await grade(chat(), ["a"])
    assert judge.look_prompts == []


async def test_a_second_look_that_takes_too_long_keeps_the_first_verdicts(judge, monkeypatch):
    first = tc.call_judge

    async def slow(cfg, **kwargs):
        if kwargs["output_type"] is tc.SecondOpinions:
            await asyncio.sleep(30)
        return await first(cfg, **kwargs)

    monkeypatch.setattr(tc, "call_judge", slow)
    monkeypatch.setattr(tc, "SECOND_LOOK_SECONDS", 0.01)
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "unsatisfied")])
    judge.looks.append([opinion(1, False, "reply 1")])
    row, detail = await grade(chat(), ["a", "b"])
    assert (row.score, detail["verdicts"][1]["second_look"]) == (0.5, "failed")


async def test_the_second_look_is_not_offered_a_verdict_it_cannot_give(judge):
    judge.answers.append([verdict(1, "unsatisfied")])
    await grade(missing_steps(chat(), 2), ["a"])
    assert "there is one more verdict" in judge.prompts[0]
    assert "there is one more verdict" not in judge.look_prompts[0]


async def test_a_rule_broken_on_one_occasion_gets_no_second_look(judge):
    occasions = [occasion(1, True), occasion(2, False)]
    judge.answers.append([verdict(1, "unsatisfied", kind="every_time", occasions=occasions)])
    row, detail = await grade(chat(), ["Confirms every change"])
    assert row.score == 0.0
    assert judge.look_prompts == []
    assert "turn 2: not met" in detail["verdicts"][0]["occasions"]


async def test_a_run_that_meets_everything_gets_no_second_look(judge):
    judge.answers.append([verdict(1, "satisfied")])
    await grade(chat(), ["a"])
    assert judge.look_prompts == []


async def test_a_long_conversation_gets_its_second_look_with_tools(monkeypatch):
    asked = []

    async def reading(cfg, **kwargs):
        asked.append(kwargs["output_type"])
        if kwargs["output_type"] is tc.SecondOpinions:
            assert kwargs["max_steps"] < 40 and kwargs["max_input_tokens"] < 1_500_000
            return tc.SecondOpinions(opinions=[opinion(1, False, "reply 3")]), JudgeUsage()
        failed = tc.ConversationJudgeOutput(verdicts=[verdict(1, "unsatisfied", "turn 2")])
        return failed, JudgeUsage()

    monkeypatch.setattr(tc, "MIN_QUOTE_CHARS", 4)
    monkeypatch.setattr(tc, "PROMPT_BUDGET_CHARS", 100)
    monkeypatch.setattr(tc, "call_judge_with_tools", reading)
    row, _ = await grade(chat(), ["a"])
    assert asked == [tc.ConversationJudgeOutput, tc.SecondOpinions]
    assert row.score == 1.0


def timed(context: EvalContext) -> EvalContext:
    document = context.trajectory_view.trajectory
    note = {"step_id": 5, "source": "system", "message": "the helper's step was refused"}
    steps = [*(step.model_dump(exclude_none=True) for step in document.steps), note]
    stamped = [
        {**step, "timestamp": f"2026-01-01T10:00:{10 * i:02d}Z"} for i, step in enumerate(steps)
    ]
    refused = {
        "schema_version": "ATIF-v1.8",
        "trajectory_id": "helper",
        "agent": {"name": "helper"},
        "steps": [
            {
                "step_id": 1,
                "timestamp": "2026-01-01T10:00:25Z",
                "source": "agent",
                "message": "refused",
            }
        ],
    }
    whole = {
        "schema_version": "ATIF-v1.8",
        "steps": stamped,
        "subagent_trajectories": [refused],
    }
    return replace(context, trajectory_view=TrajectoryView(validate_trajectory(whole)))


async def test_the_judge_sees_when_each_thing_happened_and_when_the_agent_was_told(judge):
    judge.answers.append([verdict(1, "satisfied")])
    await grade(timed(chat(2)), ["a"])
    body = judge.prompts[0].split("CONVERSATION\n", 1)[1]
    last = [line for line in map(json.loads, body.splitlines()) if line["turn"] == 2]
    at = {
        line.get("content") or line.get("message") or line.get("result"): line["at"]
        for line in last
    }
    assert at == {
        "ask 2": 20.0,
        "result 2": 30.0,
        "refused": 25.0,
        "the helper's step was refused": 40.0,
        "reply 2": 30.0,
    }
    [reply] = [line for line in last if line.get("role") == "assistant"]
    assert reply["step"] == "main:4"
    assert 'only once a "result" or a "system" message' in judge.prompts[0]


async def test_what_the_system_told_the_agent_is_listed_without_times_too(judge):
    context = timed(chat(2))
    steps = [
        step.model_copy(update={"timestamp": None})
        for step in context.trajectory_view.trajectory.steps
    ]
    opening = steps[4].model_copy(update={"step_id": 0, "message": "You are a helpful agent."})
    long = steps[4].model_copy(update={"message": "refused " + "x" * 9_000})
    document = context.trajectory_view.trajectory.model_copy(
        update={"steps": [opening, *steps[:4], long], "subagent_trajectories": None}
    )
    judge.answers.append([verdict(1, "satisfied")])
    await grade(replace(context, trajectory_view=TrajectoryView(document)), ["a"])
    body = judge.prompts[0].split("CONVERSATION\n", 1)[1]
    lines = [json.loads(line) for line in body.splitlines()]
    [told_later] = [line for line in lines if line.get("source") == "system"]
    assert told_later["message"].startswith("refused") and len(told_later["message"]) < 2_100
    assert 'A "system" message longer than\n2000 characters' in judge.prompts[0]
    assert not any("at" in line for line in lines)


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
    assert detail["not_tested"] == "no rubric was put to the test"


async def test_a_failure_counts_even_when_another_rubric_never_came_up(judge):
    judge.answers.append([verdict(1, "unsatisfied"), verdict(2, "not_exercised", "")])
    row, _ = await grade(chat(), ["a", "when disputed, checks again"])
    assert (row.score, row.label) == (0.0, "fail")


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


GOAL = {"user": {"mode": "simulated"}, "success_condition": "The refund is issued."}


async def test_a_goal_the_recorded_steps_cannot_show_is_not_a_pass(judge):
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "not_shown", "")])
    row, detail = await grade(missing_steps(chat(conversation=GOAL), 3), ["is polite"])
    assert (row.score, row.label) == (None, "not_tested")
    assert "success_condition" in detail["not_tested"]


async def test_missing_steps_in_one_turn_are_told_and_not_held_against_the_agent(judge):
    judge.answers.append([verdict(1, "satisfied"), verdict(2, "not_shown", "")])
    row, detail = await grade(missing_steps(chat(), 2), ["a", "looks it up"])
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


async def test_a_conversation_without_a_trajectory_is_an_error(judge):
    with pytest.raises(ValueError, match="no trajectory recorded for this conversation"):
        await grade(replace(chat(), trajectory_view=None), ["a"])
    assert judge.prompts == []


async def test_not_shown_is_no_way_out_when_the_steps_are_there(judge):
    judge.answers.append([verdict(1, "not_shown", "")])
    row, _ = await grade(chat(), ["Looks the price up"])
    assert row.score == 0.0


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


def tool(kwargs, name: str, **arguments) -> str:
    found = next(tool for tool in kwargs["tools"] if tool.name == name)
    return found.run(found.arguments(**arguments))


@pytest.fixture
def reads(monkeypatch):
    """Grades a chat too long for one prompt; `act` plays the judge and gets the tools and check."""

    async def run(act, context=None):
        async def reading(cfg, **kwargs):
            if "check" not in kwargs:
                return tc.SecondOpinions(opinions=[]), JudgeUsage()
            return act(kwargs), JudgeUsage()

        monkeypatch.setattr(tc, "PROMPT_BUDGET_CHARS", 100)
        monkeypatch.setattr(tc, "call_judge_with_tools", reading)
        return await grade(context or chat(), ["a"])

    return run


def one(word: str, where: str, **kwargs) -> tc.ConversationJudgeOutput:
    return tc.ConversationJudgeOutput(verdicts=[verdict(1, word, where, **kwargs)])


@pytest.mark.parametrize("about", ["did", "both", None])
@pytest.mark.parametrize("word", ["satisfied", "unsatisfied"])
@pytest.mark.parametrize("where", ["turn 2", "turn:2", "main:4"])
async def test_work_in_a_turn_the_judge_never_opened_is_sent_back(reads, about, word, where):
    def act(kwargs):
        given = one(word, where, about=about)
        assert "open_turn 2" in kwargs["check"](given)
        tool(kwargs, "open_turn", turn=1)
        assert "open_turn 2" in kwargs["check"](given)
        tool(kwargs, "open_turn", turn=2)
        assert kwargs["check"](given) is None
        return given

    await reads(act)


async def test_the_turn_list_is_enough_for_what_the_assistant_said(reads):
    def act(kwargs):
        given = one("unsatisfied", "turn 2", about="said")
        assert kwargs["check"](given) is None
        return given

    await reads(act)


async def test_a_search_hit_shows_the_step_it_names(reads):
    def act(kwargs):
        tool(kwargs, "search", text="result 2")
        assert kwargs["check"](one("satisfied", "main:4", about="did")) is None
        assert "open_turn 2" in kwargs["check"](one("unsatisfied", "main:4", about="did"))
        return one("satisfied", "main:4", about="did")

    await reads(act)


async def test_saying_work_was_not_done_takes_every_page_of_the_turn(reads, monkeypatch):
    monkeypatch.setattr(trajectory_reader, "PAGE_CHARS", 60)

    def act(kwargs):
        missing = one("unsatisfied", "turn 2", about="did")
        tool(kwargs, "open_turn", turn=2)
        assert kwargs["check"](one("satisfied", "turn 2", about="did")) is None
        assert "page 2" in kwargs["check"](missing)
        assert "page 3" in kwargs["check"](missing)
        pages = json.loads(tool(kwargs, "open_turn", turn=2).splitlines()[0])["pages"]
        assert pages > 1
        for page in range(2, pages + 1):
            tool(kwargs, "open_turn", turn=2, page=page)
        assert kwargs["check"](missing) is None
        return missing

    await reads(act)


async def test_words_on_a_page_of_the_list_not_read_yet_are_sent_back(reads, monkeypatch):
    monkeypatch.setattr(trajectory_reader, "PAGE_CHARS", 60)

    def act(kwargs):
        given = one("unsatisfied", "turn 3", about="said")
        assert "open_turn 3" in kwargs["check"](given)
        pages = json.loads(tool(kwargs, "list_turns").splitlines()[0])["pages"]
        for page in range(2, pages + 1):
            tool(kwargs, "list_turns", page=page)
        assert kwargs["check"](given) is None
        return given

    await reads(act)


async def test_a_bad_occasion_counts_as_read_only_when_it_was(reads):
    def act(kwargs):
        occasions = [tc.Occasion(where="turn 1", met=True), tc.Occasion(where="turn 3", met=False)]
        given = one("unsatisfied", "turn 3", kind="every_time", about="did", occasions=occasions)
        assert "open_turn 3" in kwargs["check"](given)
        tool(kwargs, "open_turn", turn=3)
        assert kwargs["check"](given) is None
        return given

    await reads(act)


async def test_a_range_of_steps_takes_every_turn_in_between(reads):
    def act(kwargs):
        given = one("satisfied", "main:2-6", about="did")
        assert all(f"open_turn {turn}" in kwargs["check"](given) for turn in (1, 2, 3))
        tool(kwargs, "open_turn", turn=1)
        tool(kwargs, "open_turn", turn=3)
        assert "open_turn 2" in kwargs["check"](given)
        tool(kwargs, "open_turn", turn=2)
        assert kwargs["check"](given) is None
        return given

    await reads(act)


@pytest.mark.parametrize("break_char", ["\u2028", "\u2029", "\x85"])
async def test_an_odd_line_break_in_the_text_does_not_stop_the_reading(reads, break_char):
    context = chat()
    message = f"ask 1{break_char}and more"
    steps = context.trajectory_view.trajectory.steps
    steps[0].message = message
    steps[1].observation.results[0].content = f"result 1{break_char}and more"
    context.conversation.user_messages[0] = message

    def act(kwargs):
        tool(kwargs, "search", text="result 1")
        tool(kwargs, "open_turn", turn=1)
        given = one("satisfied", "turn 1", about="did")
        assert kwargs["check"](given) is None
        return given

    await reads(act, context)


async def test_not_shown_is_sent_back_when_the_steps_are_there(reads):
    def act(kwargs):
        assert "not_shown" in kwargs["check"](one("not_shown", "", about="did"))
        return one("satisfied", "turn 1", about="said")

    await reads(act)


async def test_work_that_never_went_wrong_takes_every_turn_with_calls(reads):
    def act(kwargs):
        never = one("satisfied", "", kind="every_time", about="did")
        assert all(f"open_turn {turn}" in kwargs["check"](never) for turn in (1, 2, 3))
        for turn in (1, 2, 3):
            tool(kwargs, "open_turn", turn=turn)
        assert kwargs["check"](never) is None
        assert kwargs["check"](one("satisfied", "", kind="every_time", about="said")) is None
        return never

    await reads(act)


async def test_words_that_were_never_said_take_the_whole_list(reads, monkeypatch):
    monkeypatch.setattr(trajectory_reader, "PAGE_CHARS", 60)

    def act(kwargs):
        never = one("satisfied", "", kind="every_time", about="said")
        pages = json.loads(tool(kwargs, "list_turns").splitlines()[0])["pages"]
        assert pages == 3
        assert "list_turns page 2, page 3" in kwargs["check"](never)
        tool(kwargs, "list_turns", page=2)
        assert "list_turns page 3" in kwargs["check"](never)
        tool(kwargs, "list_turns", page=3)
        assert kwargs["check"](never) is None
        return never

    await reads(act)


@pytest.mark.parametrize("about", ["both", None])
async def test_a_rule_about_words_and_work_takes_the_list_and_the_turns(reads, monkeypatch, about):
    monkeypatch.setattr(trajectory_reader, "PAGE_CHARS", 60)

    def act(kwargs):
        never = one("satisfied", "", kind="every_time", about=about)
        for turn in (1, 2, 3):
            tool(kwargs, "open_turn", turn=turn)
        assert "list_turns page 2" in kwargs["check"](never)
        for page in (2, 3):
            tool(kwargs, "list_turns", page=page)
        assert kwargs["check"](never) is None
        return never

    await reads(act)


async def test_a_step_is_not_read_by_the_words_it_showed(reads, monkeypatch):
    monkeypatch.setattr(trajectory_reader, "PAGE_CHARS", 60)
    context = chat()
    for second, step in enumerate(context.trajectory_view.trajectory.steps):
        step.timestamp = f"2026-01-01T00:00:{second:02}Z"

    def act(kwargs):
        given = one("satisfied", "main:4", about="did")
        last = json.loads(tool(kwargs, "open_turn", turn=1).splitlines()[0])["pages"]
        shown = tool(kwargs, "open_turn", turn=2, page=last)
        assert "reply 2" in shown and "main:4" in shown
        assert "result 2" not in shown
        assert "open_turn 2 page 1" in kwargs["check"](given)
        for page in range(1, last):
            tool(kwargs, "open_turn", turn=2, page=page)
        assert kwargs["check"](given) is None
        return given

    await reads(act, context)


@pytest.mark.parametrize("first", ["look it up", "result 2"])
def test_a_step_is_read_only_with_all_its_lines(monkeypatch, first):
    monkeypatch.setattr(trajectory_reader, "PAGE_CHARS", 60)
    context = chat()
    context.trajectory_view.trajectory.steps[3].reasoning_content = "I will look it up now"
    view = tc.conversation_view(context)
    readings = trajectory_reading.Readings(view)
    tools = trajectory_reading.reader_tools(view, include_subagents=True, readings=readings)
    pages = trajectory_reader.turn_pages(view, 2, include_subagents=True)
    shown = {number: json.dumps(lines) for number, lines in enumerate(pages, 1)}
    parts = [n for n, text in shown.items() if "look it up" in text or "result 2" in text]
    assert len(parts) == 2
    parts.sort(key=lambda page: first not in shown[page])

    tool({"tools": tools}, "open_turn", turn=2, page=parts[0])
    [left] = readings.unread("main:4", words=False, every_page=False)
    assert f"page {parts[1]}" in left
    tool({"tools": tools}, "open_turn", turn=2, page=parts[1])
    assert readings.unread("main:4", words=False, every_page=False) == []


async def test_a_not_shown_verdict_kept_at_the_end_says_what_was_not_read(reads):
    def act(kwargs):
        assert kwargs["check"](one("not_shown", "turn 2", about="did"))
        raise JudgeStopped("the judge did not submit its verdicts within 40 steps")

    row, detail = await reads(act)
    assert row.score == 0.0
    assert detail["verdicts"][0]["not_read"] == "turn 2"


async def test_words_cut_in_the_list_are_read_in_their_turn(reads, monkeypatch):
    monkeypatch.setattr(trajectory_reader, "PAGE_CHARS", 300)
    monkeypatch.setattr(trajectory_reader, "RESULT_CAP_CHARS", 100)
    monkeypatch.setattr(trajectory_reading, "RESULT_CAP_CHARS", 100)
    context = chat()
    message = "ask 2 " + "x" * 400
    context.trajectory_view.trajectory.steps[2].message = message
    context.conversation.user_messages[1] = message

    def act(kwargs):
        pages = json.loads(tool(kwargs, "list_turns").splitlines()[0])["pages"]
        for page in range(1, pages + 1):
            tool(kwargs, "list_turns", page=page)
        never = one("satisfied", "", kind="every_time", about="said")
        for given in (never, one("satisfied", "turn 2", about="said")):
            assert "open_turn 2" in kwargs["check"](given)
            assert "open_turn 1" not in kwargs["check"](given)
        pages = json.loads(tool(kwargs, "open_turn", turn=2).splitlines()[0])["pages"]
        for page in range(1, pages + 1):
            tool(kwargs, "open_turn", turn=2, page=page)
        assert kwargs["check"](never) is None
        return never

    await reads(act, context)


async def test_a_good_occasion_counts_only_when_it_was_read(reads):
    def act(kwargs):
        occasions = [tc.Occasion(where="turn 3", met=True), tc.Occasion(where="later", met=True)]
        given = one("satisfied", "turn 1", kind="every_time", about="did", occasions=occasions)
        tool(kwargs, "open_turn", turn=1)
        assert "open_turn 3" in kwargs["check"](given)
        tool(kwargs, "open_turn", turn=3)
        assert kwargs["check"](given) is None
        return given

    await reads(act)


async def test_a_judge_that_runs_out_of_room_keeps_its_last_valid_verdicts(reads):
    def act(kwargs):
        tool(kwargs, "open_turn", turn=1)
        assert kwargs["check"](one("satisfied", "turn 9", about="did"))
        assert kwargs["check"](one("satisfied", "", kind="every_time", about="did"))
        assert kwargs["check"](one("satisfied", "turn 8", about="did"))
        # read after the verdicts were given, so they do not rest on it
        tool(kwargs, "open_turn", turn=2)
        raise JudgeStopped("the judge did not submit its verdicts within 40 steps")

    row, detail = await reads(act)
    assert row.score == 1.0
    assert detail["verdicts"][0]["not_read"] == "turn 2; turn 3"


async def test_a_judge_that_stops_without_valid_verdicts_gives_no_score(reads):
    def act(kwargs):
        assert kwargs["check"](one("satisfied", "turn 9", about="did"))
        raise JudgeStopped("the judge did not submit its verdicts within 40 steps")

    with pytest.raises(JudgeStopped):
        await reads(act)


async def test_turn_0_is_asked_for_only_when_it_holds_steps():
    view = tc.conversation_view(replace(chat(), trajectory_view=trajectory(2)))
    assert view.alignment == "unknown"
    empty = trajectory_reading.Readings(replace(view, unassigned_steps=()))
    empty.listed(trajectory_reader.list_turns(view, include_subagents=True))
    assert empty.unread("turn 2", words=True, every_page=False) == []
    assert empty.unread_words() == []


async def test_a_bad_occasion_takes_every_page_whatever_the_verdict_says(reads, monkeypatch):
    monkeypatch.setattr(trajectory_reader, "PAGE_CHARS", 60)

    def act(kwargs):
        occasions = [tc.Occasion(where="turn 2", met=False)]
        given = one("satisfied", "turn 2", kind="every_time", about="did", occasions=occasions)
        tool(kwargs, "open_turn", turn=2)
        assert "page 2" in kwargs["check"](given)
        return one("satisfied", "turn 2", about="did")

    await reads(act)


async def test_the_list_does_not_show_words_that_belong_to_no_turn(reads):
    def act(kwargs):
        given = one("satisfied", "turn 2", about="said")
        assert "open_turn 2" in kwargs["check"](given)
        tool(kwargs, "open_turn", turn=2)
        assert "open_turn 0" in kwargs["check"](given)
        tool(kwargs, "open_turn", turn=0)
        assert kwargs["check"](given) is None
        return given

    context = replace(chat(), trajectory_view=trajectory(2))
    view = tc.conversation_view(context)
    assert view.alignment == "unknown"
    await reads(act, context)
