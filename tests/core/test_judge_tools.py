import json

import pytest
import respx
from pydantic import BaseModel
from respx import MockResponse

from evalkit.contracts.settings import JudgeSettings
from evalkit.core.judge import (
    SUBMIT_TOOL,
    JudgeStopped,
    JudgeTool,
    JudgeUsage,
    call_judge_with_tools,
    configure_litellm,
)

CFG = JudgeSettings(base_url="https://judge.test/v1", model="judge-model")
URL = "https://judge.test/v1/chat/completions"


class Verdict(BaseModel):
    score: float


class TurnArgs(BaseModel):
    index: int


OPENED: list[int] = []


def open_turn(args: TurnArgs) -> str:
    OPENED.append(args.index)
    return f"turn {args.index} body"


TOOLS = [JudgeTool("open_turn", "Open one turn.", TurnArgs, open_turn)]


@pytest.fixture(autouse=True)
def litellm_configured():
    configure_litellm()
    OPENED.clear()


@pytest.fixture
def llm():
    with respx.mock(assert_all_called=False) as router:
        yield router


def reply(
    *calls: tuple[str, dict | str | None],
    content: str | None = None,
    ids: list[str | None] | None = None,
) -> MockResponse:
    call_ids = ids if ids is not None else [f"call{i}" for i in range(len(calls))]
    tool_calls = [
        {
            "id": call_ids[i],
            "type": "function",
            "function": {
                "name": name,
                "arguments": args if args is None or isinstance(args, str) else json.dumps(args),
            },
        }
        for i, (name, args) in enumerate(calls)
    ]
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return MockResponse(
        200,
        json={
            "id": "c1",
            "object": "chat.completion",
            "created": 0,
            "model": "judge-model",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
        },
    )


async def judge(**kwargs) -> tuple[Verdict, JudgeUsage]:
    return await call_judge_with_tools(
        CFG,
        api_key="k",
        system_prompt="sys",
        user_prompt="rubrics",
        tools=TOOLS,
        output_type=Verdict,
        evaluator_name="trajectory_rubrics",
        **kwargs,
    )


def bodies(route) -> list[dict]:
    return [json.loads(call.request.content) for call in route.calls]


def tool_messages(body: dict) -> list[str]:
    return [m["content"] for m in body["messages"] if m["role"] == "tool"]


def tool_ids(body: dict) -> list[str]:
    return [m["tool_call_id"] for m in body["messages"] if m["role"] == "tool"]


async def test_reads_with_a_tool_then_submits(llm):
    route = llm.post(URL).mock(
        side_effect=[reply(("open_turn", {"index": 2})), reply((SUBMIT_TOOL, {"score": 0.5}))]
    )
    verdict, usage = await judge()
    assert verdict == Verdict(score=0.5)
    assert usage == JudgeUsage(input_tokens=200, output_tokens=20)
    assert OPENED == [2]
    first, second = bodies(route)
    assert [t["function"]["name"] for t in first["tools"]] == ["open_turn", SUBMIT_TOOL]
    assert first["tools"][1]["function"]["parameters"] == Verdict.model_json_schema()
    assert first["tool_choice"] == "required"
    assert "response_format" not in first
    assert tool_messages(second) == ["turn 2 body"]
    assert tool_ids(second) == ["call0"]
    assert second["messages"][2]["tool_calls"][0]["function"]["name"] == "open_turn"


async def test_an_unknown_tool_is_answered_with_the_tool_names(llm):
    route = llm.post(URL).mock(
        side_effect=[reply(("open_page", {})), reply((SUBMIT_TOOL, {"score": 1}))]
    )
    await judge()
    assert tool_messages(bodies(route)[1]) == [
        "there is no tool named open_page: use one of ['open_turn', 'submit']"
    ]


async def test_bad_tool_arguments_are_answered_not_raised(llm):
    route = llm.post(URL).mock(
        side_effect=[
            reply(("open_turn", '{"index": "two"}')),
            reply((SUBMIT_TOOL, {"score": 1})),
        ]
    )
    await judge()
    assert tool_messages(bodies(route)[1])[0].startswith(
        "the arguments for open_turn are not valid"
    )
    assert OPENED == []


async def test_invalid_verdicts_are_sent_back_for_another_try(llm):
    route = llm.post(URL).mock(
        side_effect=[reply((SUBMIT_TOOL, {"score": "high"})), reply((SUBMIT_TOOL, {"score": 1}))]
    )
    verdict, _ = await judge()
    assert verdict.score == 1
    assert tool_messages(bodies(route)[1])[0].startswith("the verdicts are not valid")


async def test_a_reply_without_a_tool_call_is_asked_to_call_one(llm):
    route = llm.post(URL).mock(
        side_effect=[reply(content="thinking"), reply((SUBMIT_TOOL, {"score": 1}))]
    )
    await judge()
    assert bodies(route)[1]["messages"][-1] == {
        "role": "user",
        "content": "Call a tool, or submit your verdicts.",
    }
    assert "tool_calls" not in bodies(route)[1]["messages"][2]


async def test_a_submit_beside_another_call_ends_the_loop(llm):
    route = llm.post(URL).mock(
        return_value=reply(("open_turn", {"index": 1}), (SUBMIT_TOOL, {"score": 0.25}))
    )
    verdict, _ = await judge()
    assert verdict.score == 0.25
    assert route.call_count == 1
    assert OPENED == [1]


async def test_verdicts_sent_beside_a_read_are_checked_as_if_it_had_not_happened(llm):
    both = reply(("open_turn", {"index": 1}), (SUBMIT_TOOL, {"score": 0.25}))
    route = llm.post(URL).mock(side_effect=[both, reply((SUBMIT_TOOL, {"score": 0.75}))])
    verdict, _ = await judge(check=lambda _: None if OPENED else "open turn 1 first")
    assert verdict.score == 0.75
    assert tool_messages(bodies(route)[1])[0] == "turn 1 body"
    assert "open turn 1 first" in tool_messages(bodies(route)[1])[1]


async def test_an_invalid_submit_beside_another_call_answers_both(llm):
    route = llm.post(URL).mock(
        side_effect=[
            reply(("open_turn", {"index": 1}), (SUBMIT_TOOL, {"score": "high"})),
            reply((SUBMIT_TOOL, {"score": 1})),
        ]
    )
    await judge()
    second = bodies(route)[1]
    assert tool_ids(second) == ["call0", "call1"]
    assert tool_messages(second)[0] == "turn 1 body"
    assert tool_messages(second)[1].startswith("the verdicts are not valid")


async def test_missing_and_repeated_call_ids_get_ids_of_their_own(llm):
    route = llm.post(URL).mock(
        side_effect=[
            reply(
                ("open_turn", {"index": 1}),
                ("open_turn", {"index": 2}),
                ("open_turn", {"index": 3}),
                ids=["a", "a", None],
            ),
            reply((SUBMIT_TOOL, {"score": 1})),
        ]
    )
    await judge()
    second = bodies(route)[1]
    sent = [c["id"] for c in second["messages"][2]["tool_calls"]]
    assert sent[:2] == ["a", "call_0_1"]
    assert sent[2] and len(set(sent)) == 3
    assert tool_ids(second) == sent


async def test_null_arguments_are_sent_back_as_an_empty_object(llm):
    route = llm.post(URL).mock(
        side_effect=[reply((SUBMIT_TOOL, None)), reply((SUBMIT_TOOL, {"score": 1}))]
    )
    await judge()
    second = bodies(route)[1]
    assert second["messages"][2]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert tool_messages(second)[0].startswith("the verdicts are not valid")


async def test_an_empty_reply_is_not_sent_back_and_the_nudge_joins_the_prompt(llm):
    route = llm.post(URL).mock(side_effect=[reply(), reply(), reply((SUBMIT_TOOL, {"score": 1}))])
    await judge()
    nudged = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "rubrics\n\nCall a tool, or submit your verdicts."},
    ]
    assert bodies(route)[1]["messages"] == nudged
    assert bodies(route)[2]["messages"] == nudged


async def test_a_tool_call_resets_the_count_of_plain_replies(llm):
    route = llm.post(URL).mock(
        side_effect=[
            reply(content="a"),
            reply(content="b"),
            reply(("open_turn", {"index": 1})),
            reply(content="c"),
            reply(content="d"),
            reply((SUBMIT_TOOL, {"score": 1})),
        ]
    )
    verdict, _ = await judge()
    assert verdict.score == 1
    assert route.call_count == 6


async def test_the_check_sends_failing_verdicts_back(llm):
    route = llm.post(URL).mock(
        side_effect=[reply((SUBMIT_TOOL, {"score": 2})), reply((SUBMIT_TOOL, {"score": 1}))]
    )
    verdict, _ = await judge(check=lambda v: "score is over 1" if v.score > 1 else None)
    assert verdict.score == 1
    assert tool_messages(bodies(route)[1]) == ["the verdicts are not valid: score is over 1"]


@pytest.mark.parametrize("name", [SUBMIT_TOOL, "open_turn"])
async def test_a_clashing_tool_name_is_refused_before_any_call(llm, name):
    route = llm.post(URL).mock(return_value=reply((SUBMIT_TOOL, {"score": 1})))
    tools = [*TOOLS, JudgeTool(name, "x", TurnArgs, open_turn)]
    with pytest.raises(ValueError, match="must be unique"):
        await call_judge_with_tools(
            CFG,
            api_key="k",
            system_prompt="sys",
            user_prompt="rubrics",
            tools=tools,
            output_type=Verdict,
            evaluator_name="trajectory_rubrics",
        )
    assert route.call_count == 0


async def test_replies_without_tool_calls_stop_the_loop(llm):
    route = llm.post(URL).mock(return_value=reply(content="the answer is 0.5"))
    with pytest.raises(JudgeStopped, match="3 times in a row without calling a tool"):
        await judge()
    assert route.call_count == 3


async def test_the_step_cap_stops_the_loop(llm):
    route = llm.post(URL).mock(return_value=reply(("open_turn", {"index": 1})))
    with pytest.raises(JudgeStopped, match="within 3 steps"):
        await judge(max_steps=3)
    assert route.call_count == 3


async def test_the_token_cap_stops_the_loop_and_usage_is_kept(llm):
    route = llm.post(URL).mock(return_value=reply(("open_turn", {"index": 1})))
    usage = JudgeUsage()
    with pytest.raises(JudgeStopped, match="200 input tokens .* over the limit of 150"):
        await judge(max_input_tokens=150, usage=usage)
    assert route.call_count == 2
    assert usage.input_tokens == 200


async def test_the_token_cap_counts_only_this_loop(llm):
    route = llm.post(URL).mock(return_value=reply(("open_turn", {"index": 1})))
    usage = JudgeUsage(input_tokens=1000)
    with pytest.raises(JudgeStopped, match="200 input tokens"):
        await judge(max_input_tokens=150, usage=usage)
    assert route.call_count == 2
    assert usage.input_tokens == 1200


async def test_usage_at_the_token_cap_still_calls(llm):
    route = llm.post(URL).mock(return_value=reply(("open_turn", {"index": 1})))
    with pytest.raises(JudgeStopped):
        await judge(max_input_tokens=200)
    assert route.call_count == 3
