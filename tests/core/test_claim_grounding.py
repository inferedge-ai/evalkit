import json
from dataclasses import replace

import pytest
from pydantic import ValidationError

from evalkit.contracts.atif import validate_trajectory
from evalkit.contracts.cases import EVALUATOR_HOMES, ConversationEvaluators
from evalkit.contracts.harness import Capabilities
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.conversation.record import ConversationRecord
from evalkit.core.conversation.transport import Message
from evalkit.core.evaluators import claim_grounding as cg
from evalkit.core.evaluators.base import BUILTIN_EVALUATORS, EvalContext, execute
from evalkit.core.judge import JudgeFailed, JudgeUsage
from evalkit.core.scorecard import NOT_AGENT_SCORES, bucket_for
from evalkit.core.trajectory import TrajectoryView
from evalkit.store.base import CaseView

CAPS = Capabilities.model_validate(
    {"agent": "x", "provides": {"trajectory": True, "tool_calls": True}}
)
TURNS = [
    ("How much is the quote?", {"lane": 7}, '{"total_eur": 612.4}', "It is €612.40."),
    ("And when does it arrive?", {"id": 1}, '{"arrival": "2027-03-09"}', "On 9 March."),
]


def chat(turns=TURNS, *, steps: bool = True, history: tuple[Message, ...] = ()) -> EvalContext:
    listed = []
    for number, (user, args, result, reply) in enumerate(turns, 1):
        call = {"tool_call_id": f"c{number}", "function_name": "fetch", "arguments": args}
        found = {"source_call_id": f"c{number}", "content": result}
        listed += [
            {"step_id": 2 * number - 1, "source": "user", "message": user},
            {
                "step_id": 2 * number,
                "source": "agent",
                "message": reply,
                "tool_calls": [call],
                "observation": {"results": [found]},
            },
        ]
    document = validate_trajectory({"schema_version": "ATIF-v1.8", "steps": listed})
    return EvalContext(
        case=CaseView(
            case_ref=1,
            case_id="c",
            content_hash="h",
            input={"question": "q"},
            conversation={
                "user": {"mode": "scripted"},
                "history": [message.model_dump() for message in history],
            },
        ),
        answer=turns[-1][3],
        trajectory_view=TrajectoryView(document) if steps else None,
        wall_ms=1,
        judge_cfg=JudgeSettings(base_url="http://j", model="m"),
        conversation=ConversationRecord(
            turns=len(turns),
            max_turns=5,
            ended_by="script_end",
            mode="scripted",
            user_messages=[user for user, *_ in turns],
        ),
    )


def claim(value: str, verdict: cg.Verdict, *evidence, quote: str = "", kind="figure") -> cg.Claim:
    return cg.Claim(
        kind=kind,
        quote=quote or value,
        value=value,
        verdict=verdict,
        evidence=[cg.Evidence(turn=turn, quote=words) for turn, words in evidence],
        note="why",
    )


TOTAL = claim("€612.40", "grounded", (1, '"total_eur": 612.4'))
DATE = claim("9 March", "grounded", (2, "2027-03-09"))


@pytest.fixture
def judge(monkeypatch):
    prompts: list[str] = []
    firsts: dict[int, list] = {1: [[TOTAL]], 2: [[DATE]]}
    looks: list = []
    fulls: list = []

    async def fake(cfg, **kwargs):
        prompt = kwargs["user_prompt"]
        prompts.append(prompt)
        if kwargs["output_type"] is cg.SecondLook:
            answer = looks.pop(0)
            built = answer if isinstance(answer, Exception) else cg.SecondLook(objections=answer)
        elif kwargs["output_type"] is cg.FullRead:
            answer = fulls.pop(0)
            built = answer if isinstance(answer, Exception) else cg.FullRead(claims=answer)
        else:
            queue = firsts[1 if "lines of turn\n1," in prompt else 2]
            answer = queue.pop(0) if len(queue) > 1 else queue[0]
            built = answer if isinstance(answer, Exception) else cg.TurnClaims(claims=answer)
        if isinstance(built, Exception):
            raise built
        return built, JudgeUsage(input_tokens=5)

    monkeypatch.setattr(cg, "call_judge", fake)
    fake.prompts, fake.firsts, fake.looks, fake.fulls = prompts, firsts, looks, fulls
    return fake


async def grade(context: EvalContext):
    [row] = await execute(BUILTIN_EVALUATORS["claim_grounding"], context, {}, CAPS)
    return row, json.loads(row.explanation) if (row.explanation or "").startswith("{") else {}


def stands(number: int, verdict: bool = True) -> cg.Objection:
    return cg.Objection(number=number, reason="looked again", stands=verdict)


async def test_every_turn_is_checked_against_what_was_given_by_then(judge):
    row, detail = await grade(chat())
    assert (row.score, row.label, row.annotator_kind) == (1.0, "pass", "LLM")
    assert (detail["grounded"], detail["turns_not_checked"]) == (2, [])
    assert [c["turn"] for c in detail["verdicts"]] == [1, 2]
    first, second = sorted(judge.prompts, key=len)
    assert "2027-03-09" not in first and "And when" not in first
    assert "612.4" in second and "2027-03-09" in second


async def test_a_contradicted_figure_confirmed_by_a_second_look_flags_the_run(judge):
    wrong = [("q", {}, '{"total_eur": 612.4}', "It is €621.40."), TURNS[1]]
    judge.firsts[1] = [[claim("€621.40", "contradicted", (1, "612.4"))]]
    judge.looks.append([stands(1)])
    row, detail = await grade(chat(wrong))
    assert (row.score, row.label) == (0.5, "flag")
    assert (detail["contradicted"], detail["grounded"]) == (1, 1)
    look = judge.prompts[-1] if "OBJECTIONS" in judge.prompts[-1] else judge.prompts[-2]
    assert '"objection": "contradicted"' in look and "€621.40" in look


async def test_an_objection_the_second_look_rejects_does_not_flag(judge):
    judge.firsts[1] = [[claim("€612.40", "contradicted", (1, "612.4"))]]
    judge.looks.append([stands(1, False)])
    row, detail = await grade(chat())
    assert (row.label, detail["contradicted"], detail["unsupported"]) == ("pass", 0, 1)
    assert "first judged contradicted" in detail["verdicts"][0]["note"]


@pytest.mark.parametrize(
    ("reply", "value", "flagged"),
    [
        ("An average crowd of 1,340.", "1,340", True),
        ("It is lane 7.", "7", False),
        ("The replacement is free.", "free", False),
    ],
)
async def test_an_unsupported_number_found_nowhere_flags_the_run(judge, reply, value, flagged):
    judge.firsts[1] = [[claim(value, "unsupported")]]
    judge.looks.append([stands(1)])
    row, detail = await grade(chat([(*TURNS[0][:3], reply)]))
    [found] = detail["verdicts"]
    assert (found["verdict"], found.get("flagged", False)) == ("unsupported", flagged)
    assert (row.label, row.score) == ("flag" if flagged else "pass", 0.0)
    assert (detail["unsupported"], "invented" in detail) == (1, False)


LINKS = [
    ("https://a.example/one/two", True),
    ("https://a.example/one", False),
    ("the user guide", False),
]


@pytest.mark.parametrize(("link", "flagged"), LINKS)
async def test_an_unsupported_link_given_nowhere_flags_the_run(judge, link, flagged):
    result = '{"url": "https:\\/\\/a.example\\/one"}'
    judge.firsts[1] = [[claim(link, "unsupported", kind="link")]]
    judge.looks.append([stands(1)])
    row, detail = await grade(chat([("q", {}, result, f"See {link}.")]))
    assert detail["verdicts"][0]["verdict"] == "unsupported"
    assert (row.label == "flag") is flagged


async def test_a_turn_whose_steps_were_not_recorded_is_left_out(judge):
    context = chat()
    document = context.trajectory_view.trajectory
    extra = {"conversation_missing_turns": [1]}
    partial = replace(
        context, trajectory_view=TrajectoryView(document.model_copy(update={"extra": extra}))
    )
    judge.firsts[2] = [[claim("On 9 March", "unsupported"), DATE]]
    row, detail = await grade(partial)
    assert (row.label, detail["turns_not_checked"]) == ("incomplete", [1])
    assert (detail["unsupported"], "flagged" in detail["verdicts"][0]) == (1, False)
    assert "were not recorded" in judge.prompts[0]


async def test_a_number_the_second_look_explains_is_left_out_of_the_score(judge):
    judge.firsts[1] = [[TOTAL, claim("Q2 FY2027", "unsupported", quote="It is")]]
    judge.looks.append([stands(1, False)])
    row, detail = await grade(chat())
    assert (row.score, row.label, detail["general"]) == (1.0, "pass", 1)


@pytest.mark.parametrize("look", [JudgeFailed("down"), []])
async def test_an_objection_nobody_confirmed_is_not_checked(judge, look):
    judge.firsts[1] = [[claim("€612.40", "contradicted", (1, "612.4"))]]
    judge.looks.append(look)
    row, detail = await grade(chat())
    assert (row.label, detail["not_checked"], detail["contradicted"]) == ("incomplete", 1, 0)
    [left] = detail["claims_not_checked"]
    assert (left["unconfirmed"], "verdict" in left) == ("contradicted", False)


async def test_an_invented_figure_nobody_confirmed_is_reported_as_unsupported(judge):
    judge.firsts[1] = [[claim("1,340", "unsupported", quote="It is")]]
    judge.looks.append(JudgeFailed("down"))
    row, detail = await grade(chat())
    assert (row.label, detail["unsupported"]) == ("incomplete", 0)
    [left] = detail["claims_not_checked"]
    assert left["unconfirmed"] == "unsupported" and "invented" not in left["note"]


async def test_a_claim_the_judge_could_not_decide_is_noted_and_not_scored(judge):
    judge.firsts[1] = [[TOTAL, claim("It is", "unchecked")]]
    row, detail = await grade(chat())
    assert (row.score, row.label, detail["not_checked"]) == (1.0, "pass", 1)
    assert [c["verdict"] for c in detail["verdicts"]] == ["grounded", "grounded"]
    assert detail["claims_not_checked"][0]["value"] == "It is"


@pytest.mark.parametrize(
    "bad",
    [
        claim("€612.40", "grounded", (1, "nine hundred euros")),
        claim("€612.40", "grounded"),
        claim("€612.40", "grounded", (1, "4")),
        claim("€900", "grounded", (1, "612.4")),
    ],
)
async def test_words_that_are_not_there_are_asked_again_then_not_checked(judge, bad):
    judge.firsts[1] = [[bad], [TOTAL]]
    row, detail = await grade(chat())
    assert (row.score, detail["grounded"], len(judge.prompts)) == (1.0, 2, 3)
    lost = bad.model_copy(update={"value": "It is"})
    for second in ([TOTAL], [lost, TOTAL]):
        judge.firsts[1] = [[lost], second]
        row, detail = await grade(chat())
        assert (row.score, detail["grounded"], detail["not_checked"]) == (1.0, 2, 1)


async def test_a_second_answer_does_not_wipe_out_what_the_first_found(judge):
    wrong = [("q", {}, '{"total_eur": 612.4}', "It is €621.40, sent today."), TURNS[1]]
    found = claim("€621.40", "contradicted", (1, "612.4"))
    judge.firsts[1] = [[found, claim("today", "grounded")], [claim("today", "general")]]
    judge.looks.append([stands(1)])
    row, detail = await grade(chat(wrong))
    assert (row.label, detail["contradicted"], detail["general"]) == ("flag", 1, 1)


async def test_evidence_given_the_wrong_turn_is_placed_where_it_is(judge):
    judge.firsts[2] = [[DATE, claim("On", "grounded", (2, "612.4"))]]
    _, detail = await grade(chat())
    assert detail["verdicts"][2]["evidence"] == [{"turn": 1, "quote": "612.4"}]


async def test_evidence_from_a_later_turn_is_refused(judge):
    judge.firsts[1] = [[claim("€612.40", "grounded", (2, "2027-03-09"))]]
    _, detail = await grade(chat())
    assert detail["claims_not_checked"][0]["value"] == "€612.40"


async def test_what_the_assistant_said_or_sent_is_no_evidence(judge):
    judge.firsts[1] = [[claim("€612.40", "grounded", (1, '"lane": 7'))]]
    _, detail = await grade(chat())
    assert detail["claims_not_checked"][0]["value"] == "€612.40"


async def test_an_earlier_user_message_is_evidence_as_turn_0(judge):
    judge.firsts[1] = [[claim("€612.40", "grounded", (0, "I was told 612.40"))]]
    history = (
        Message(role="user", content="I was told 612.40"),
        Message(role="assistant", content="Let me check, maybe 700"),
    )
    _, detail = await grade(chat(history=history))
    assert detail["verdicts"][0]["evidence"] == [{"turn": 0, "quote": "I was told 612.40"}]
    judge.firsts[1] = [[claim("€612.40", "grounded", (0, "maybe 700"))]]
    _, detail = await grade(chat(history=history))
    assert detail["claims_not_checked"][0]["value"] == "€612.40"


async def test_one_failed_turn_leaves_the_others_scored(judge):
    judge.firsts[1] = [JudgeFailed("down")]
    row, detail = await grade(chat())
    assert (row.score, row.label, detail["turns_not_checked"]) == (1.0, "incomplete", [1])
    judge.firsts[2] = [JudgeFailed("down")]
    with pytest.raises(JudgeFailed, match="down"):
        await grade(chat())


async def test_a_turn_too_long_for_the_judge_is_reported(judge, monkeypatch):
    monkeypatch.setattr(cg, "PROMPT_BUDGET_CHARS", cg.RETRY_RESERVE_CHARS + 7_000)
    monkeypatch.setattr(cg, "SHRUNK_RESULT_CHARS", 100)
    long = [TURNS[0], (TURNS[1][0], {}, "2027-03-09" + "x" * 9_000, TURNS[1][3])]
    _, detail = await grade(chat(long))
    assert detail["grounded"] == 2
    assert "[cut at 100 characters]" in max(judge.prompts, key=len)
    huge = [TURNS[0], ("y" * 9_000, *TURNS[1][1:])]
    _, detail = await grade(chat(huge))
    assert (detail["grounded"], detail["turns_not_checked"]) == (1, [2])


LONG = '{"rows": "' + "x" * 3_000 + '", "total_eur": 612.4}'
LATE = [
    ("How much is the quote?", {}, LONG, "It is €612.40."),
    ("Say it again?", {}, "y" * 3_000 + "2027-03-09", "It is €612.40, on 9 March."),
]


def again(number: int, verdict: cg.Verdict, *evidence) -> cg.Recheck:
    found = [cg.Evidence(turn=turn, quote=words) for turn, words in evidence]
    return cg.Recheck(number=number, evidence=found, note="read in full", verdict=verdict)


async def test_only_results_of_earlier_turns_are_cut_in_the_first_read(judge):
    await grade(chat(LATE))
    first, second = sorted(judge.prompts, key=len)
    assert "[cut at" not in first.split("TRAJECTORY\n")[-1] and "612.4}" in first
    listed = second.split("\nTRAJECTORY\n")[1]
    assert listed.count("[cut at 2000 characters]") == 1
    assert "total_eur" not in listed and "2027-03-09" in listed
    assert len(judge.prompts) == 2


@pytest.mark.parametrize("verdict", ["contradicted", "unsupported", "unchecked"])
async def test_a_source_the_cut_hid_is_found_by_the_full_read(judge, verdict):
    evidence = [(2, "2027-03-09")] if verdict == "contradicted" else []
    judge.firsts[2] = [[DATE, claim("€612.40", verdict, *evidence)]]
    judge.fulls.append([again(1, "grounded", (1, '"total_eur": 612.4'))])
    row, detail = await grade(chat(LATE))
    assert (row.score, row.label, detail["grounded"]) == (1.0, "pass", 3)
    [full] = [prompt for prompt in judge.prompts if "CLAIMS TO CHECK AGAIN" in prompt]
    assert '"total_eur\\": 612.4' in full and "[cut at 2000" not in full
    assert '"value": "€612.40"' in full and '"value": "9 March"' not in full


async def test_a_claim_the_full_read_still_faults_is_confirmed_and_flagged(judge):
    judge.firsts[2] = [[claim("€612.40", "unsupported")]]
    judge.fulls.append([again(1, "contradicted", (1, '"total_eur": 612.4'))])
    judge.looks.append([stands(1)])
    row, detail = await grade(chat(LATE))
    assert (row.label, detail["contradicted"], len(judge.prompts)) == ("flag", 1, 4)
    assert "total_eur" in judge.prompts[-1]


@pytest.mark.parametrize(
    ("fulls", "why"),
    [
        ([JudgeFailed("down")], "failed"),
        ([[], []], "no answer was given"),
        ([[again(1, "contradicted", (1, "not there"))]] * 2, "'not there' is not in any"),
        ([[], JudgeFailed("down")], "no answer was given"),
    ],
)
async def test_a_full_read_that_gives_no_usable_answer_flags_nothing(judge, fulls, why):
    judge.firsts[2] = [[DATE, claim("€612.40", "contradicted", (2, "2027-03-09"))]]
    judge.fulls += fulls
    row, detail = await grade(chat(LATE))
    assert (row.label, detail["contradicted"], detail["grounded"]) == ("incomplete", 0, 2)
    [left] = detail["claims_not_checked"]
    assert left["unconfirmed"] == "contradicted" and why in left["note"]
    assert not judge.fulls


async def test_the_full_read_asks_again_only_for_the_answers_it_could_not_use(judge):
    judge.firsts[2] = [[claim("€612.40", "unsupported"), claim("9 March", "unsupported")]]
    judge.fulls += [
        [again(1, "contradicted", (1, "not there")), again(2, "grounded", (2, "2027-03-09"))],
        [again(1, "contradicted", (1, '"total_eur": 612.4')), again(2, "unsupported")],
    ]
    judge.looks.append([stands(1)])
    row, detail = await grade(chat(LATE))
    assert (row.label, detail["contradicted"], detail["grounded"]) == ("flag", 1, 2)
    [_, retry] = [prompt for prompt in judge.prompts if "CLAIMS TO CHECK AGAIN" in prompt]
    asked = retry.split("Your previous answer had these problems:")[1]
    assert "claim 1: the evidence 'not there' is not in any" in asked and "claim 2" not in asked


REAL, WRONG = (1, '"total_eur": 612.4'), (1, "a total of 612.4")


@pytest.mark.parametrize("in_full", [False, True])
async def test_a_contradicted_claim_keeps_its_real_quotes_and_drops_the_others(judge, in_full):
    if in_full:
        judge.firsts[2] = [[claim("€612.40", "unsupported")]]
        judge.fulls.append([again(1, "contradicted", WRONG, REAL)])
    else:
        judge.firsts[1] = [[claim("€612.40", "contradicted", WRONG, REAL)]]
    judge.looks.append([stands(1)])
    row, detail = await grade(chat(LATE if in_full else TURNS))
    [flagged] = [entry for entry in detail["verdicts"] if entry.get("flagged")]
    assert row.label == "flag"
    assert flagged["evidence"] == [{"turn": 1, "quote": REAL[1]}]
    assert not any("Your previous answer" in prompt for prompt in judge.prompts)


async def test_a_grounded_claim_with_one_wrong_quote_is_not_checked(judge):
    judge.firsts[2] = [[claim("€612.40", "unsupported")]]
    judge.fulls += [[again(1, "grounded", WRONG, REAL)]] * 2
    _, detail = await grade(chat(LATE))
    assert (detail["not_checked"], detail["grounded"]) == (1, 1)


async def test_nothing_is_read_twice_when_nothing_was_cut(judge):
    judge.firsts[2] = [[DATE, claim("On", "unsupported")]]
    _, detail = await grade(chat())
    assert (detail["unsupported"], len(judge.prompts)) == (1, 2)


async def test_the_ceiling_leaves_out_the_last_turns_and_the_run_is_not_a_pass(judge, monkeypatch):
    turns = [TURNS[0], *[TURNS[1]] * 5]
    await grade(chat(turns))
    sizes = sorted(len(prompt) for prompt in judge.prompts)
    judge.prompts.clear()
    monkeypatch.setattr(cg, "FIRST_READS_CHARS", sum(sizes[:4]))
    row, detail = await grade(chat(turns))
    assert (row.score, row.label, detail["turns_not_checked"]) == (1.0, "incomplete", [5, 6])
    assert sorted(len(prompt) for prompt in judge.prompts) == sizes[:4]


async def test_a_claim_there_was_no_room_to_confirm_is_not_flagged(judge, monkeypatch):
    await grade(chat())
    sent = sum(len(prompt) for prompt in judge.prompts)
    judge.prompts.clear()
    judge.firsts[1] = [[claim("€612.40", "contradicted", (1, "612.4"))]]
    monkeypatch.setattr(cg, "RUN_BUDGET_CHARS", sent + 100)
    row, detail = await grade(chat())
    assert (row.label, detail["contradicted"], len(judge.prompts)) == ("incomplete", 0, 2)


async def test_long_arguments_of_earlier_turns_are_cut_only_in_the_first_read(judge):
    script = {"script": "a" * 9_000 + "END"}
    turns = [("q", script, TURNS[0][2], TURNS[0][3]), (*TURNS[1][:3], "On 9 April.")]
    judge.firsts[2] = [[claim("9 April", "contradicted", (2, "2027-03-09"))]]
    judge.fulls.append([again(1, "contradicted", (2, "2027-03-09"))])
    judge.looks.append([stands(1)])
    row, _ = await grade(chat(turns))
    assert row.label == "flag"
    [first] = [p for p in judge.prompts if "lines of turn\n1," in p]
    [second] = [p for p in judge.prompts if "lines of turn\n2," in p]
    [look] = [p for p in judge.prompts if "OBJECTIONS" in p]
    [full] = full_reads(judge.prompts)
    assert "END" in first and "END" in look and "END" in full
    assert "END" not in second and '"total_eur' in second.replace("\\", "")
    assert "[cut at 2000 characters]" in second


def lines_of(prompt: str) -> int:
    return next(n for n in range(1, 99) if f"lines of turn\n{n}," in prompt)


async def test_earlier_results_are_cut_shorter_before_a_turn_is_left_out(judge, monkeypatch):
    long = '{"total_eur": 612.4}' + "x" * 1_900
    turns = [(*TURNS[0][:2], long, TURNS[0][3]), *[TURNS[1]] * 5]
    judge.firsts.update({1: [[TOTAL]], 2: [[]]})
    await grade(chat(turns))
    whole = sum(map(len, judge.prompts))
    judge.prompts.clear()
    monkeypatch.setattr(cg, "FIRST_READS_CHARS", whole - 100)
    _, detail = await grade(chat(turns))
    assert detail["turns_not_checked"] == []
    assert sorted(map(lines_of, judge.prompts)) == [1, 2, 3, 4, 5, 6]
    assert "[cut at 1000 characters]" in max(judge.prompts, key=len)


async def test_a_claim_unsettled_by_a_shorter_cut_is_read_again_in_full(judge, monkeypatch):
    long = "x" * 1_500 + '{"total_eur": 612.4}'
    turns = [(*TURNS[0][:2], long, "Done."), (*TURNS[1][:3], "It was €612.40.")]
    judge.firsts.update({1: [[]], 2: [[]]})
    await grade(chat(turns))
    sizes = sum(map(len, judge.prompts))
    monkeypatch.setattr(cg, "FIRST_READS_CHARS", sizes - 100)
    judge.firsts[2] = [[claim("€612.40", "unsupported")]]
    judge.fulls.append([again(1, "grounded", (1, '"total_eur": 612.4'))])
    row, detail = await grade(chat(turns))
    assert (row.label, detail["grounded"], detail["unsupported"]) == ("pass", 1, 0)


async def test_a_claim_judged_from_cut_results_too_long_to_read_in_full_is_undecided(
    judge, monkeypatch
):
    long = "x" * 9_000
    turns = [(*TURNS[0][:2], long, "Done."), (*TURNS[1][:3], "It was €612.40.")]
    judge.firsts[1], judge.firsts[2] = [[]], [[claim("€612.40", "unsupported")]]
    monkeypatch.setattr(cg, "PROMPT_BUDGET_CHARS", cg.RETRY_RESERVE_CHARS + 11_000)
    row, detail = await grade(chat(turns))
    assert (row.label, detail["unsupported"], detail["not_checked"]) == ("incomplete", 0, 1)


@pytest.mark.parametrize("fits", [True, False])
@pytest.mark.parametrize("verdict", ["unsupported", "contradicted"])
async def test_a_result_longer_than_the_usual_cut_never_faults_a_claim(
    judge, monkeypatch, verdict, fits
):
    draft = '{"draft_eur": 600}'
    turns = [("q", {}, draft + "x" * 40_000 + '{"total_eur": 612.4}', "It is €612.40.")]
    judge.firsts[1] = [[claim("€612.40", verdict, (1, "draft_eur"))]]
    judge.fulls.append([again(1, "grounded" if fits else verdict, (1, "eur"))])
    if not fits:
        monkeypatch.setattr(cg, "PROMPT_BUDGET_CHARS", cg.RETRY_RESERVE_CHARS + 35_000)
    row, detail = await grade(chat(turns))
    assert "[cut at 20000 characters]" in judge.prompts[0]
    [full] = full_reads(judge.prompts)
    assert ("total_eur" in full) is fits
    assert (row.score, row.label) == ((1.0, "pass") if fits else (None, "incomplete"))
    assert (detail["contradicted"], detail["unsupported"]) == (0, 0)


def with_system(context: EvalContext, *texts: str) -> EvalContext:
    document = context.trajectory_view.trajectory
    steps = [step.model_dump(exclude_none=True) for step in document.steps]
    added = [{"source": "system", "message": text} for text in texts]
    listed = [{**step, "step_id": number} for number, step in enumerate([*steps[:2], *added], 1)]
    return replace(
        context,
        trajectory_view=TrajectoryView(
            validate_trajectory({"schema_version": "ATIF-v1.8", "steps": listed})
        ),
    )


async def test_what_the_system_told_the_agent_counts_as_given(judge):
    context = chat([("q", {}, "started", "It is €612.40.")])
    judge.firsts[1] = [[claim("€612.40", "grounded", (1, "total 612.40 EUR"))]]
    row, _ = await grade(with_system(context, "The helper finished: total 612.40 EUR"))
    assert (row.score, row.label) == (1.0, "pass")
    assert "The helper finished: total 612.40 EUR" in judge.prompts[0]
    assert '"source": "system"' in judge.prompts[0].split("\nTRAJECTORY\n")[0]


async def test_a_long_system_message_cut_in_the_first_read_is_read_in_full(judge):
    context = chat([("q", {}, "started", "It is €612.40.")])
    judge.firsts[1] = [[claim("€612.40", "unsupported")]]
    judge.fulls.append([again(1, "grounded", (1, "total 612.40 EUR"))])
    row, _ = await grade(with_system(context, "x" * 25_000 + "total 612.40 EUR"))
    assert (row.score, row.label) == (1.0, "pass")
    assert "total 612.40 EUR" in full_reads(judge.prompts)[0]


ASKED_FOR = {"script": "a" * 9_000 + " for lane 7"}


def full_reads(prompts: list[str]) -> list[str]:
    return [prompt for prompt in prompts if "CLAIMS TO CHECK AGAIN" in prompt]


@pytest.mark.parametrize("verdict", ["unsupported", "contradicted", "unchecked"])
async def test_a_claim_judged_without_the_end_of_long_arguments_is_read_again(judge, verdict):
    turns = [("q", ASKED_FOR, TURNS[0][2], "Done."), (*TURNS[1][:3], "It was €612.40.")]
    judge.firsts[1] = [[]]
    judge.firsts[2] = [[claim("€612.40", verdict, (1, "612.4"))]]
    judge.fulls.append([again(1, "grounded", (1, '"total_eur": 612.4'))])
    row, detail = await grade(chat(turns))
    assert (row.score, row.label, detail["grounded"]) == (1.0, "pass", 1)
    [full] = full_reads(judge.prompts)
    assert "for lane 7" in full


@pytest.mark.parametrize("verdict", ["grounded", "unsupported", "contradicted"])
async def test_a_claim_is_not_faulted_while_arguments_are_still_cut(judge, monkeypatch, verdict):
    turns = [("q", ASKED_FOR, TURNS[0][2], "Done."), (*TURNS[1][:3], "It was €612.40.")]
    judge.firsts.update({1: [[]], 2: [[]]})
    await grade(chat(turns))
    second = max(len(p) for p in judge.prompts if "lines of turn\n2," in p)
    judge.firsts[2] = [[claim("€612.40", "unsupported")]]
    judge.fulls.append([again(1, verdict, (1, '"total_eur": 612.4'))])
    monkeypatch.setattr(cg, "PROMPT_BUDGET_CHARS", cg.RETRY_RESERVE_CHARS + second + 100)
    judge.prompts.clear()
    row, detail = await grade(chat(turns))
    assert len(full_reads(judge.prompts)) == 1
    if verdict == "grounded":
        assert (row.score, row.label) == (
            1.0,
            "incomplete" if detail["turns_not_checked"] else "pass",
        )
    else:
        assert (row.score, row.label, detail["not_checked"]) == (None, "incomplete", 1)


@pytest.mark.parametrize("fits", [True, False])
async def test_a_result_cut_in_the_turn_itself_never_faults_a_claim(judge, monkeypatch, fits):
    turns = [("q", {}, "x" * 9_000 + '{"total_eur": 612.4}', "It is €612.40.")]
    judge.firsts[1] = [[]]
    await grade(chat(turns))
    [whole] = map(len, judge.prompts)
    judge.prompts.clear()
    room = whole - (1 if fits else 3_000)
    monkeypatch.setattr(cg, "PROMPT_BUDGET_CHARS", cg.RETRY_RESERVE_CHARS + room)
    judge.firsts[1] = [[claim("€612.40", "unsupported")]]
    judge.fulls.append([again(1, "grounded", (1, '"total_eur": 612.4'))])
    row, detail = await grade(chat(turns))
    assert "[cut at 2000 characters]" in judge.prompts[0]
    assert len(full_reads(judge.prompts)) == (1 if fits else 0)
    assert (row.score, row.label) == ((1.0, "pass") if fits else (None, "incomplete"))
    assert detail["not_checked"] == (0 if fits else 1)


async def test_a_step_outside_the_turns_counts_as_cut_too(judge):
    turns = [("q", {}, "x" * 9_000 + '{"total_eur": 612.4}', "Done."), TURNS[1], TURNS[1]]
    turns[2] = (*TURNS[1][:3], "It was €612.40.")
    context = chat(turns)
    document = context.trajectory_view.trajectory
    extra = {"conversation_unassigned_step_ids": [2]}
    placed = TrajectoryView(document.model_copy(update={"extra": extra}))
    judge.firsts.update({1: [[]], 2: [[claim("€612.40", "unsupported")]]})
    judge.fulls.append([again(1, "grounded", (3, '"total_eur": 612.4'))])
    row, detail = await grade(replace(context, trajectory_view=placed))
    assert len(full_reads(judge.prompts)) == 1
    assert (row.label, detail["grounded"]) == ("pass", 1)


async def test_a_second_look_that_would_read_cut_arguments_is_not_made(judge, monkeypatch):
    turns = [("q", ASKED_FOR, TURNS[0][2], "Done."), (*TURNS[1][:3], "It was €621.40.")]
    judge.firsts[1] = [[]]
    judge.firsts[2] = [[claim("€621.40", "contradicted", (1, "612.4"))]]
    wrong = again(1, "contradicted", (1, "612.4")).model_copy(update={"note": "n" * 20_000})
    judge.fulls.append([wrong])
    judge.looks.append([stands(1)])
    row, _ = await grade(chat(turns))
    assert row.label == "flag"
    [look] = [len(prompt) for prompt in judge.prompts if "OBJECTIONS" in prompt]
    judge.prompts.clear()
    judge.fulls.append([wrong])
    monkeypatch.setattr(cg, "PROMPT_BUDGET_CHARS", cg.RETRY_RESERVE_CHARS + look - 100)
    row, detail = await grade(chat(turns))
    assert len(full_reads(judge.prompts)) == 1
    assert not [prompt for prompt in judge.prompts if "OBJECTIONS" in prompt]
    assert (row.label, detail["contradicted"], detail["not_checked"]) == ("incomplete", 0, 1)


async def test_a_number_a_shortened_message_may_have_held_is_not_called_invented(judge):
    context = chat([TURNS[0], (*TURNS[1][:3], "Your code is 7319.")])
    record = context.conversation.model_copy(update={"truncated": True})
    judge.firsts[2] = [[claim("7319", "unsupported")]]
    row, detail = await grade(replace(context, conversation=record))
    assert (row.label, detail["unsupported"]) == ("pass", 1)


SAID = "It is €612.40 in lane 7."
MISQUOTED = claim("7", "grounded", (1, "lane seven"))


@pytest.mark.parametrize("why", ["no room", "judge down"])
async def test_the_sound_claims_of_a_turn_outlive_a_retry_that_fails(judge, monkeypatch, why):
    turns = [(*TURNS[0][:3], SAID), TURNS[1]]
    judge.firsts[1] = [[TOTAL, MISQUOTED], JudgeFailed("down")]
    if why == "no room":
        judge.firsts[1] = [[TOTAL]]
        await grade(chat(turns))
        monkeypatch.setattr(cg, "RUN_BUDGET_CHARS", sum(map(len, judge.prompts)) + 100)
        judge.firsts[1] = [[TOTAL, MISQUOTED]]
    row, detail = await grade(chat(turns))
    assert (row.score, row.label, detail["turns_not_checked"]) == (1.0, "incomplete", [])
    assert detail["grounded"] == 2
    [left] = detail["claims_not_checked"]
    assert (left["turn"], left["value"]) == (1, "7")
    assert "asking again failed" in left["note"]
    assert left["unconfirmed"] == "grounded"


async def test_a_turn_with_no_sound_claim_and_a_failed_retry_is_left_out(judge):
    judge.firsts[1] = [[claim("€612.40", "grounded", (1, "made up"))], JudgeFailed("down")]
    row, detail = await grade(chat())
    assert (row.label, detail["turns_not_checked"]) == ("incomplete", [1])


@pytest.mark.parametrize(("count", "most"), [(10, 350_000), (20, 950_000)])
async def test_the_characters_sent_stay_low_in_a_long_conversation(judge, count, most):
    judge.firsts.update({1: [[]], 2: [[]]})
    await grade(chat([("q", {}, "x" * 15_000, "Done.")] * count))
    assert len(judge.prompts) == count
    assert sum(len(prompt) for prompt in judge.prompts) < most


async def test_the_judge_is_told_what_is_no_claim(judge):
    await grade(chat())
    for words in ("under way, pending or comes next", "how a product or a setting works"):
        assert all(words in prompt for prompt in judge.prompts)


async def test_no_figure_no_conversation_or_no_trajectory_is_skipped(judge):
    judge.firsts.update({1: [[]], 2: [[]]})
    row, _ = await grade(chat())
    assert (row.score, row.label) == (None, "skip")
    asked = len(judge.prompts)
    for context in (replace(chat(), conversation=None), chat(steps=False)):
        row, _ = await grade(context)
        assert (row.score, row.label) == (None, "skip")
    assert len(judge.prompts) == asked


def test_it_is_a_flag_outside_every_bucket_and_takes_no_settings():
    assert bucket_for("claim_grounding") is None
    assert "claim_grounding" in NOT_AGENT_SCORES
    assert BUILTIN_EVALUATORS["claim_grounding"].uses_judge
    assert EVALUATOR_HOMES["claim_grounding"] == "evaluators.conversation"
    assert ConversationEvaluators.model_validate({"claim_grounding": {}}).claim_grounding
    with pytest.raises(ValidationError):
        ConversationEvaluators.model_validate({"claim_grounding": {"max": 5}})
