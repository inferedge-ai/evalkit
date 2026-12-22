from typing import Annotated, Any

from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from evalkit.contracts.harness import Provides
from evalkit.contracts.notes import API_TYPES

NonEmptyText = Annotated[str, StringConstraints(min_length=1)]


class JudgeParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    seed: int | None = None
    stop: NonEmptyText | list[NonEmptyText] | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    logit_bias: dict[str, float] | None = None
    service_tier: NonEmptyText | None = None
    verbosity: NonEmptyText | None = None
    thinking: dict[str, Any] | None = None
    api_version: NonEmptyText | None = None


JUDGE_PARAMS = frozenset(JudgeParams.model_fields)


def check_api_type(api_type: str) -> str:
    if api_type not in API_TYPES:
        raise ValueError(f"unknown api_type {api_type!r}; one of {', '.join(sorted(API_TYPES))}")
    return api_type


class JudgeSettings(BaseModel):
    """The LLM judge an experiment uses; exported from `evalkit.sdk` as `Judge`.

    Set exactly one of `provider` or `base_url`. With `provider`, the judge is served
    by an LLM provider configured on the evalkit server: judge-using built-in
    evaluators run on the server with its stored key. With `base_url`, you bring your
    own judge: those evaluators run on your machine, with `api_key`.

    Attributes:
        provider: The name of an LLM provider configured on the server.
        base_url: The endpoint the judge calls. It must support structured output.
        api_key: The key for `base_url`. Sent only to `base_url`; never stored on the
            evalkit server or shown.
        api_type: How to call `base_url`, as a LiteLLM provider: `openai` (the default,
            any OpenAI-compatible server), `litellm_proxy`, `anthropic`, `gemini`,
            `openrouter`, `azure`, `hosted_vllm`, `ollama_chat` and others. Only with
            `base_url`; a provider judge uses its provider's API type.
        model: The model name as the endpoint knows it, for example `gpt-5` on OpenAI
            or `vertex_ai/gemini-2.5-flash` on a LiteLLM proxy.
        reasoning_effort: Passed to the model as `reasoning_effort`; sent only when set,
            and dropped for models that do not take it.
        max_tokens: The most tokens one judge reply may use; sent only when set.
        params: Other sampling parameters passed to the model as they are, for example
            `{"temperature": 0}`. Only `temperature`, `top_p`, `top_k`, `seed`, `stop`,
            `frequency_penalty`, `presence_penalty`, `logit_bias`, `service_tier`,
            `verbosity`, `thinking` and `api_version` are accepted.
    """

    model_config = ConfigDict(extra="forbid")

    provider: str | None = None
    base_url: str | None = None
    api_key: str | None = Field(default=None, exclude=True, repr=False)
    api_type: str | None = None
    model: str
    reasoning_effort: str | None = None
    max_tokens: int | None = Field(None, ge=1)
    params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("api_type")
    @classmethod
    def _check_api_type(cls, api_type: str | None) -> str | None:
        return api_type if api_type is None else check_api_type(api_type)

    @field_validator("params")
    @classmethod
    def _check_params(cls, params: dict[str, Any]) -> dict[str, Any]:
        refused = sorted(set(params) - JUDGE_PARAMS)
        if refused:
            raise ValueError(
                f"judge params not accepted: {', '.join(refused)}; "
                f"accepted: {', '.join(sorted(JUDGE_PARAMS))}"
            )
        JudgeParams.model_validate(params)
        return params

    @model_validator(mode="after")
    def _check_one_endpoint(self) -> "JudgeSettings":
        if (self.provider is None) == (self.base_url is None):
            raise ValueError("a judge sets exactly one of provider or base_url")
        if self.provider is not None and self.api_key is not None:
            raise ValueError(
                "a provider judge uses the server's stored key; api_key goes with base_url"
            )
        if self.provider is not None and self.api_type is not None:
            raise ValueError(
                "a provider judge uses its provider's api_type; api_type goes with base_url"
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def _drop_concurrency(cls, data: Any) -> Any:
        if isinstance(data, dict) and "concurrency" in data:
            return {k: v for k, v in data.items() if k != "concurrency"}
        return data


class SimulatorSettings(BaseModel):
    """How the simulated user of a conversation case is played; exported from
    `evalkit.sdk` as `Simulator`.

    The simulated user calls the experiment's judge endpoint. Every field left unset
    takes the judge's value, `seed` included when the judge's sampling parameters
    set one.

    Attributes:
        model: The model that plays the user, as the judge's endpoint knows it.
        temperature: The sampling temperature of the simulated user's replies,
            from 0 to 2.
        seed: Passed to the model as `seed`, for models that take one; 0 or more.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    model: str | None = Field(default=None, min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    seed: int | None = Field(default=None, ge=0)


DEFAULT_APP_RUNS_CRON = "*/5 * * * *"
MAX_APP_RUNS_PER_PASS = 1000


class AgentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_concurrent_runs: int = Field(default=4, ge=1)
    trajectory_wait_seconds: int = Field(default=60, ge=0)
    run_timeout_seconds: int = Field(default=840, ge=0)
    conversation_timeout_seconds: int = Field(default=3600, ge=1)
    poll_interval_seconds: int = Field(default=5, ge=0)
    stop_grace_seconds: int = Field(default=120, ge=0)
    provides: dict[str, bool | list[str]] | None = None
    input_schema: dict | None = None
    trace_source: str | None = None
    project: str | None = None
    trace_filter: str | None = None
    import_settle_seconds: int = Field(default=15, ge=0)
    import_wait_seconds: int = Field(default=120, ge=0)
    app_runs_cron: str = DEFAULT_APP_RUNS_CRON
    app_runs_per_pass: int = Field(default=100, ge=1, le=MAX_APP_RUNS_PER_PASS)

    @model_validator(mode="after")
    def _check_trace_source(self) -> "AgentSettings":
        if (self.trace_source is None) != (self.project is None):
            raise ValueError("trace_source and project go together: set both or neither")
        if self.trace_filter is not None and self.trace_source is None:
            raise ValueError("trace_filter needs trace_source")
        return self

    @field_validator("provides")
    @classmethod
    def _check_provides(
        cls, provides: dict[str, bool | list[str]] | None
    ) -> dict[str, bool | list[str]] | None:
        if provides is not None:
            Provides.model_validate(provides)
        return provides

    @field_validator("input_schema")
    @classmethod
    def _check_input_schema(cls, schema: dict | None) -> dict | None:
        if schema is not None:
            try:
                validator_for(schema).check_schema(schema)
            except SchemaError as exc:
                raise ValueError(f"input_schema is not a valid JSON Schema: {exc.message}") from exc
        return schema


class RemoteEvaluatorSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: str
    timeout_seconds: int = Field(default=120, ge=1)
