import json

import httpx
import pytest
import respx
from pydantic import BaseModel, ValidationError
from respx import MockResponse

from evalkit.contracts.settings import JudgeSettings
from evalkit.core.judge import call_judge

CFG = JudgeSettings(base_url="https://judge.test/v1", model="judge-model")
URL = "https://judge.test/v1/chat/completions"


@pytest.fixture
def llm():
    with respx.mock(assert_all_called=False) as router:
        yield router


async def judged(cfg: JudgeSettings) -> dict:
    with respx.mock(assert_all_called=False) as router:
        route = router.post(URL).mock(
            return_value=httpx.Response(200, json=completion('{"score": 1, "reason": "ok"}'))
        )
        await call_judge(
            cfg,
            api_key="k",
            system_prompt="s",
            user_prompt="u",
            output_type=Verdict,
            evaluator_name="x",
        )
    return json.loads(route.calls[0].request.content)


class Verdict(BaseModel):
    score: float
    reason: str


def completion(content: str) -> dict:
    return {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": "judge-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


async def test_request_shape_and_parse(llm):
    route = llm.post(URL).mock(
        return_value=MockResponse(200, json=completion('{"score": 0.8, "reason": "ok"}'))
    )
    verdict, usage = await call_judge(
        CFG,
        api_key="k",
        system_prompt="sys",
        user_prompt="user",
        output_type=Verdict,
        session_id="sess-1",
        evaluator_name="answer_rubrics",
    )
    assert verdict.score == 0.8
    assert usage.input_tokens == 100 and usage.output_tokens == 20
    request = route.calls[0].request
    body = json.loads(request.content)
    assert body["model"] == "judge-model"
    assert "max_tokens" not in body and "reasoning_effort" not in body
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "Verdict", "schema": Verdict.model_json_schema()},
    }
    assert request.headers["x-litellm-session-id"] == "sess-1"
    assert request.headers["x-litellm-tags"] == "eval-judge,evaluator:answer_rubrics"


async def test_one_repair_retry(llm):
    route = llm.post(URL)
    route.side_effect = [
        MockResponse(200, json=completion("not json at all")),
        MockResponse(200, json=completion('{"score": 1.0, "reason": "fixed"}')),
    ]
    verdict, usage = await call_judge(
        CFG,
        api_key="k",
        system_prompt="sys",
        user_prompt="user",
        output_type=Verdict,
        session_id=None,
        evaluator_name="x",
    )
    assert verdict.score == 1.0
    assert route.call_count == 2
    assert usage.input_tokens == 200


async def test_second_failure_raises(llm):
    route = llm.post(URL)
    route.side_effect = [
        MockResponse(200, json=completion("bad")),
        MockResponse(200, json=completion("still bad")),
    ]
    with pytest.raises(ValidationError):
        await call_judge(
            CFG,
            api_key="k",
            system_prompt="s",
            user_prompt="u",
            output_type=Verdict,
            session_id=None,
            evaluator_name="x",
        )
    assert route.call_count == 2


async def test_model_override(llm):
    route = llm.post(URL).mock(
        return_value=MockResponse(200, json=completion('{"score": 0.5, "reason": "ok"}'))
    )
    await call_judge(
        CFG,
        api_key="k",
        system_prompt="s",
        user_prompt="u",
        output_type=Verdict,
        evaluator_name="x",
        model="other-model",
    )
    assert json.loads(route.calls[0].request.content)["model"] == "other-model"


async def test_gpt5_gets_max_completion_tokens():
    body = await judged(
        CFG.model_copy(
            update={"model": "gpt-5-mini", "max_tokens": 100, "reasoning_effort": "high"}
        )
    )
    assert body["max_completion_tokens"] == 100 and "max_tokens" not in body
    assert body["reasoning_effort"] == "high"


async def test_effort_dropped_where_the_model_does_not_take_it():
    body = await judged(
        CFG.model_copy(
            update={"model": "gpt-4.1-mini", "max_tokens": 100, "reasoning_effort": "high"}
        )
    )
    assert body["max_tokens"] == 100 and "reasoning_effort" not in body


async def test_params_pass_through():
    body = await judged(CFG.model_copy(update={"params": {"temperature": 0, "seed": 7}}))
    assert body["temperature"] == 0 and body["seed"] == 7


async def test_the_model_name_goes_to_the_base_url_as_it_is():
    body = await judged(CFG.model_copy(update={"model": "vertex_ai/gemini-3.8-flash"}))
    assert body["model"] == "vertex_ai/gemini-3.8-flash"
    proxied = await judged(
        CFG.model_copy(update={"model": "azure/gpt-5", "api_type": "litellm_proxy"})
    )
    assert proxied["model"] == "azure/gpt-5"


async def test_a_keyless_judge_sends_a_placeholder_not_the_environments_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
    with respx.mock(assert_all_called=False) as router:
        route = router.post(URL).mock(
            return_value=httpx.Response(200, json=completion('{"score": 1, "reason": "ok"}'))
        )
        await call_judge(
            CFG,
            api_key=None,
            system_prompt="s",
            user_prompt="u",
            output_type=Verdict,
            evaluator_name="x",
        )
    assert route.calls[0].request.headers["authorization"] == "Bearer none"
