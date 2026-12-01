import pytest

from evalkit.cli import main
from evalkit.cli.client import ApiError

DEFAULT = {
    "provider": "judge",
    "model": "judge-model",
    "reasoning_effort": "high",
    "max_tokens": 4096,
    "params": {"thinking": {"type": "enabled", "budget_tokens": 1024}},
}


class Found:
    def json(self) -> dict:
        return DEFAULT


class Client:
    def get_if_found(self, path: str) -> Found:
        assert path == "/api/judge-default"
        return Found()


@pytest.fixture(autouse=True)
def server_default(monkeypatch):
    monkeypatch.setattr(main, "_client", Client)


def test_a_judge_you_bring_takes_none_of_the_defaults_endpoint_settings():
    judge = main._judge_override(None, None, "https://own.test/v1", "hosted_vllm", None)
    assert judge == {
        "model": "judge-model",
        "base_url": "https://own.test/v1",
        "api_type": "hosted_vllm",
    }


def test_another_provider_takes_none_of_the_defaults_endpoint_settings():
    judge = main._judge_override(None, "other", None, None, "low")
    assert judge == {"model": "judge-model", "provider": "other", "reasoning_effort": "low"}


def test_changing_only_the_model_keeps_the_defaults_settings():
    assert main._judge_override("bigger", None, None, None, None) == {**DEFAULT, "model": "bigger"}


def test_an_api_type_needs_a_base_url():
    with pytest.raises(ApiError, match="--judge-api-type goes with --judge-base-url"):
        main._judge_override(None, None, None, "anthropic", None)
