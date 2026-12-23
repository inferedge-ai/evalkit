import json

import httpx
import pytest
import respx
from pydantic import BaseModel, ValidationError
from respx import MockResponse

from evalkit.contracts.notes import API_TYPES
from evalkit.contracts.settings import JudgeSettings
from evalkit.core import judge as judge_core
from evalkit.core.endpoints import UnsafeUrlPart
from evalkit.core.judge import (
    OPENAI_CLIENT_API_TYPES,
    JudgeFailed,
    JudgeUsage,
    call_judge,
    configure_litellm,
    hide_base_url,
)

CFG = JudgeSettings(base_url="https://judge.test/v1", model="judge-model")
URL = "https://judge.test/v1/chat/completions"


@pytest.fixture(autouse=True)
def litellm_configured():
    configure_litellm()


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


async def test_usage_passed_in_counts_failed_replies(llm):
    llm.post(URL).side_effect = [
        MockResponse(200, json=completion("bad")),
        MockResponse(200, json=completion("still bad")),
    ]
    usage = JudgeUsage(input_tokens=1)
    with pytest.raises(ValidationError):
        await call_judge(
            CFG,
            api_key="k",
            system_prompt="s",
            user_prompt="u",
            output_type=Verdict,
            evaluator_name="x",
            usage=usage,
        )
    assert usage == JudgeUsage(input_tokens=201, output_tokens=40)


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


async def ask(cfg: JudgeSettings) -> None:
    await call_judge(
        cfg,
        api_key="sk-provider",
        system_prompt="s",
        user_prompt="u",
        output_type=Verdict,
        evaluator_name="x",
    )


def test_every_api_type_has_a_client_that_refuses_redirects():
    assert OPENAI_CLIENT_API_TYPES <= set(API_TYPES)


@pytest.mark.parametrize("api_type", API_TYPES)
async def test_a_redirect_to_a_private_address_is_not_followed(llm, api_type):
    llm.route(host="judge.test").mock(
        return_value=httpx.Response(307, headers={"location": "http://10.0.0.5/internal"})
    )
    internal = llm.route(host="10.0.0.5").mock(return_value=httpx.Response(200, json={}))
    cfg = CFG.model_copy(
        update={
            "api_type": api_type,
            "params": {"api_version": "2024-10-21"} if api_type == "azure" else {},
        }
    )
    with pytest.raises(JudgeFailed, match="answered 307, a redirect"):
        await ask(cfg)
    assert not internal.called


async def test_a_refusal_names_the_status_and_the_providers_own_message(llm):
    llm.post(URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "message": "Unsupported value: 'temperature' does not support 0",
                    "type": "invalid_request_error",
                }
            },
        )
    )
    with pytest.raises(JudgeFailed) as refused:
        await ask(CFG)
    assert str(refused.value) == (
        "the judge's openai endpoint answered 400: "
        "Unsupported value: 'temperature' does not support 0"
    )


async def test_an_anthropic_refusal_shows_the_providers_message(llm):
    llm.post("https://judge.test/v1/messages").mock(
        return_value=httpx.Response(
            400,
            json={
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "max_tokens: 128000 > 32000"},
            },
        )
    )
    with pytest.raises(JudgeFailed, match="anthropic endpoint answered 400: max_tokens: 128000"):
        await ask(
            CFG.model_copy(update={"api_type": "anthropic", "base_url": "https://judge.test"})
        )


async def test_a_failing_judge_is_called_once(llm):
    route = llm.post(URL).mock(return_value=httpx.Response(503, json={"error": {"message": "x"}}))
    with pytest.raises(JudgeFailed, match="answered 503"):
        await ask(CFG)
    assert route.call_count == 1


async def test_a_judge_error_does_not_show_the_base_url(llm):
    cfg = CFG.model_copy(update={"base_url": "http://gateway.internal:4000"})
    llm.post("http://gateway.internal:4000/chat/completions").mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {"message": "no route at http://gateway.internal:4000/chat/completions"}
            },
        )
    )
    with pytest.raises(JudgeFailed) as refused:
        await ask(cfg)
    assert "gateway.internal" not in str(refused.value)
    assert str(refused.value) == (
        "the judge's openai endpoint answered 400: no route at <base URL>/chat/completions"
    )


async def test_an_unreachable_judge_does_not_show_the_base_url(llm):
    cfg = CFG.model_copy(update={"base_url": "http://gateway.internal:4000"})
    llm.post("http://gateway.internal:4000/chat/completions").mock(
        side_effect=httpx.ConnectError("cannot connect to gateway.internal:4000")
    )
    with pytest.raises(JudgeFailed) as failed:
        await ask(cfg)
    assert "gateway.internal" not in str(failed.value)


@pytest.mark.parametrize("model", ["vertex_ai/../../key/info?", "a//b", "a b"])
async def test_a_stored_unsafe_model_name_fails_without_calling(llm, model):
    route = llm.post(URL).mock(return_value=httpx.Response(200, json=completion("{}")))
    with pytest.raises(UnsafeUrlPart):
        await ask(CFG.model_copy(update={"model": model}))
    assert not route.called


def test_a_dotless_host_is_left_in_the_words_around_it():
    message = "the judge's litellm_proxy endpoint answered 500: litellm.BadRequestError"
    assert hide_base_url(message, "http://litellm") == message
    assert hide_base_url(f"{message} at http://litellm:4000/x", "http://litellm:4000") == (
        f"{message} at <base URL>/x"
    )


def test_a_dotted_host_is_hidden_wherever_it_shows():
    hidden = hide_base_url("cannot reach gateway.internal", "http://gateway.internal:4000")
    assert hidden == "cannot reach <base URL>"


async def test_tag_overrides_eval_judge(llm):
    route = llm.post(URL).mock(
        return_value=MockResponse(200, json=completion('{"score": 1, "reason": "ok"}'))
    )
    await call_judge(
        CFG,
        api_key="k",
        system_prompt="sys",
        user_prompt="user",
        output_type=Verdict,
        evaluator_name="simulated_user",
        tag="eval-simulator",
    )
    assert route.calls[0].request.headers["x-litellm-tags"] == (
        "eval-simulator,evaluator:simulated_user"
    )


async def verdict_from_judge(cfg: JudgeSettings = CFG) -> Verdict:
    parsed, _ = await call_judge(
        cfg,
        api_key="k",
        system_prompt="s",
        user_prompt="u",
        output_type=Verdict,
        evaluator_name="x",
    )
    return parsed


async def test_a_call_that_cannot_connect_is_tried_once_more_with_the_full_time(llm, monkeypatch):
    waits = []
    send = judge_core.litellm.acompletion

    async def spy(**kwargs):
        waits.append(kwargs["timeout"])
        return await send(**kwargs)

    monkeypatch.setattr(judge_core.litellm, "acompletion", spy)
    answer = httpx.Response(200, json=completion('{"score": 1, "reason": "ok"}'))
    route = llm.post(URL).mock(side_effect=[httpx.ConnectError("down"), answer])
    assert (await verdict_from_judge()).score == 1
    assert route.call_count == 2 and waits == [300, 300]


async def test_a_call_that_times_out_is_not_sent_again(llm):
    route = llm.post(URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(JudgeFailed):
        await verdict_from_judge()
    assert route.call_count == 1


@pytest.mark.parametrize("status", [429, 529])
async def test_a_busy_judge_is_tried_again_after_a_wait(llm, monkeypatch, status):
    monkeypatch.setattr("evalkit.core.judge.BUSY_WAIT_SECONDS", 0)
    busy = httpx.Response(status, json={"error": {"message": "high demand"}})
    answer = httpx.Response(200, json=completion('{"score": 1, "reason": "ok"}'))
    route = llm.post(URL).mock(side_effect=[busy, answer])
    assert (await verdict_from_judge()).score == 1
    assert route.call_count == 2


async def test_an_answered_error_is_not_tried_again(llm):
    route = llm.post(URL).mock(return_value=httpx.Response(400, json={"error": {"message": "no"}}))
    with pytest.raises(JudgeFailed):
        await verdict_from_judge()
    assert route.call_count == 1
