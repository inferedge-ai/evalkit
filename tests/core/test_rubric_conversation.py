import json

import pytest

from evalkit.contracts.atif import validate_trajectory
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.conversation.record import ConversationRecord
from evalkit.core.evaluators import presentation, rubrics
from evalkit.core.evaluators.base import EvalContext
from evalkit.core.judge import JudgeUsage
from evalkit.core.trajectory import TrajectoryView
from evalkit.store.base import CaseView
from tests.chats import chat_view

CHAT = [
    ("user", "How long do I fast?"),
    ("assistant", "12 hours."),
    ("user", "And water?"),
    ("assistant", "Water is fine. After 10 hours you can come in."),
]


def chat(*messages: tuple[str, str], history: list[dict] | None = None) -> EvalContext:
    spoken = messages or CHAT
    return EvalContext(
        case=CaseView(
            case_ref=1,
            case_id="c1",
            content_hash="h",
            input={"question": "q"},
            conversation={"user": {"mode": "scripted"}, "history": history or []},
        ),
        answer=spoken[-1][1],
        trajectory_view=chat_view(*spoken),
        wall_ms=1,
        judge_cfg=JudgeSettings(base_url="http://j", model="m"),
        conversation=ConversationRecord(
            turns=2,
            max_turns=4,
            ended_by="script_end",
            mode="scripted",
            user_messages=[text for role, text in spoken if role == "user"],
        ),
    )


def fact(text: str = "Says to fast for 12 hours.", **kwargs) -> dict:
    return {"rubric": text, "type": "factual_retrieval", **kwargs}


async def grade(monkeypatch, context: EvalContext, words: list[str], facts: list[dict]):
    prompts = []

    async def judge(cfg, **kwargs):
        prompts.append(kwargs["user_prompt"])
        verdicts = [
            {"index": i, "verdict": word, "note": "why", "stated": "", "source": None}
            for i, word in enumerate(words, 1)
        ]
        return kwargs["output_type"].model_validate({"verdicts": verdicts}), JudgeUsage()

    monkeypatch.setattr(rubrics, "call_judge", judge)
    rows = await rubrics.answer_rubrics(context, {"rubrics": facts})
    return {row.name: row for row in rows}, prompts


def lines(prompt: str) -> list[dict]:
    return [json.loads(line) for line in prompt.split("CONVERSATION\n", 1)[1].splitlines()]


async def test_the_judge_reads_every_message_with_its_turn(monkeypatch):
    _, [prompt] = await grade(monkeypatch, chat(), ["satisfied"], [fact()])
    assert [(line["turn"], line["role"], line["content"]) for line in lines(prompt)] == [
        (1, *CHAT[0]),
        (1, *CHAT[1]),
        (2, *CHAT[2]),
        (2, *CHAT[3]),
    ]


async def test_the_judge_is_told_how_to_treat_two_values_and_the_users_own(monkeypatch):
    _, [prompt] = await grade(monkeypatch, chat(), ["satisfied"], [fact()])
    assert "ONE FACT, SEVERAL VALUES" in prompt
    assert "nothing the user said counts" in prompt


async def test_history_the_agent_did_not_write_is_left_out(monkeypatch):
    history = [{"role": role, "content": text} for role, text in CHAT[:2]]
    context = chat(*CHAT[2:], history=history)
    _, [prompt] = await grade(monkeypatch, context, ["satisfied"], [fact()])
    assert [line["content"] for line in lines(prompt)] == [CHAT[2][1], CHAT[3][1]]


async def test_text_written_between_tool_calls_is_read(monkeypatch):
    context = chat(("user", "How long do I fast?"), ("assistant", "See above."))
    steps = [
        {"step_id": 1, "source": "user", "message": "How long do I fast?"},
        {"step_id": 2, "source": "agent", "message": "Fast for 12 hours."},
        {"step_id": 3, "source": "agent", "message": "See above."},
    ]
    context.trajectory_view = TrajectoryView(
        validate_trajectory({"schema_version": "ATIF-v1.8", "steps": steps})
    )
    _, [prompt] = await grade(monkeypatch, context, ["satisfied"], [fact()])
    assert "Fast for 12 hours." in [line["content"] for line in lines(prompt)]


@pytest.mark.parametrize(
    ("words", "score", "label"),
    [
        (["satisfied"] * 5, 1.0, "pass"),
        (["satisfied"] * 4 + ["incorrect"], 0.79, "warn"),
        (["satisfied"] * 4 + ["not_exercised"], 1.0, "pass"),
        (["satisfied", "absent", "not_exercised", "not_exercised", "absent"], 1 / 3, "fail"),
        (["not_exercised"] * 5, None, "not_tested"),
    ],
)
async def test_one_wrong_fact_fails_a_conversation(monkeypatch, words, score, label):
    rows, _ = await grade(monkeypatch, chat(), words, [fact()] * 5)
    main = rows["answer_rubric_score"]
    assert main.score == (score if score is None else pytest.approx(score))
    assert main.label == label
    detail = json.loads(main.explanation)
    assert detail.get("not_exercised", 0) == words.count("not_exercised")
    assert detail["total"] == 5 - words.count("not_exercised")


async def test_a_fact_the_user_never_asked_for_needs_no_source_verdict(monkeypatch):
    rows, prompts = await grade(monkeypatch, chat(), ["not_exercised"], [fact(source="leaflet")])
    assert len(prompts) == 1
    assert rows["answer_rubric_citation"].score is None


async def test_presentation_is_judged_over_every_reply(monkeypatch):
    prompts = []

    async def judge(cfg, **kwargs):
        prompts.append(kwargs["user_prompt"])
        verdict = presentation.PresentationVerdict(index=1, met=True, evidence="12 hours")
        return presentation.PresentationJudgeOutput(verdicts=[verdict]), JudgeUsage()

    monkeypatch.setattr(presentation, "call_judge", judge)
    [row] = await presentation.presentation_judge(
        chat(), {"rubrics": [{"rubric": "Gives a unit with every number."}]}
    )
    assert row.score == 1.0
    assert "12 hours." in prompts[0] and "Water is fine." in prompts[0]
    assert "every reply" in prompts[0]
