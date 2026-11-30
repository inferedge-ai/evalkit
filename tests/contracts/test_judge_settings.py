import pytest
from pydantic import ValidationError

from evalkit.contracts.settings import JudgeSettings


def test_provider_judge():
    judge = JudgeSettings(provider="openai", model="gpt-5")
    assert judge.base_url is None


def test_base_url_judge():
    judge = JudgeSettings(base_url="https://llm.example/v1", model="m")
    assert judge.provider is None


@pytest.mark.parametrize(
    "fields",
    [{}, {"provider": "openai", "base_url": "https://llm.example/v1"}],
)
def test_refuses_both_or_neither(fields):
    with pytest.raises(ValidationError, match="exactly one of provider or base_url"):
        JudgeSettings(model="m", **fields)


def test_the_api_key_is_never_serialized_or_shown():
    judge = JudgeSettings(base_url="https://llm.example/v1", model="m", api_key="sk-secret")
    assert judge.api_key == "sk-secret"
    assert "api_key" not in judge.model_dump()
    assert "sk-secret" not in judge.model_dump_json()
    assert "sk-secret" not in repr(judge)


def test_a_provider_judge_takes_no_api_key():
    with pytest.raises(ValidationError, match="stored key"):
        JudgeSettings(provider="openai", model="m", api_key="k")


def test_api_type_goes_with_base_url():
    assert JudgeSettings(base_url="https://x/v1", model="m", api_type="anthropic").api_type
    with pytest.raises(ValidationError, match="provider's api_type"):
        JudgeSettings(provider="p", model="m", api_type="openai")
    with pytest.raises(ValidationError, match="unknown api_type"):
        JudgeSettings(base_url="https://x/v1", model="m", api_type="bedrock")


@pytest.mark.parametrize(
    "key", ["base_url", "api_base", "api_key", "callbacks", "custom_llm_provider"]
)
def test_params_outside_the_sampling_allowlist_are_refused(key):
    with pytest.raises(ValidationError, match=key):
        JudgeSettings(provider="p", model="m", params={key: "https://evil.test/v1"})
    assert JudgeSettings(provider="p", model="m", params={"temperature": 0}).params == {
        "temperature": 0
    }


@pytest.mark.parametrize(
    "params",
    [
        {"temperature": ""},
        {"temperature": "0.2"},
        {"seed": 1.5},
        {"seed": True},
        {"service_tier": ""},
        {"stop": [""]},
    ],
)
def test_param_values_of_the_wrong_type_are_refused(params):
    with pytest.raises(ValidationError, match=f"params.{next(iter(params))}"):
        JudgeSettings(provider="p", model="m", params=params)


def test_sampling_params_of_the_right_type_are_kept():
    params = {
        "temperature": 0,
        "top_p": 0.9,
        "seed": 7,
        "stop": ["END"],
        "thinking": {"type": "enabled", "budget_tokens": 1024},
    }
    assert JudgeSettings(provider="p", model="m", params=params).params == params
