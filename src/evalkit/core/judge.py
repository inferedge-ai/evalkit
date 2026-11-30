from typing import Any

import litellm
from pydantic import BaseModel, ValidationError

from evalkit.contracts.settings import JudgeSettings

KEYLESS = "none"


class JudgeUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


def judge_headers(session_id: str | None, evaluator_name: str) -> dict[str, str]:
    headers = {"x-litellm-tags": f"eval-judge,evaluator:{evaluator_name}"}
    if session_id:
        headers["x-litellm-session-id"] = session_id
    return headers


def build_judge_params(cfg: JudgeSettings) -> dict[str, Any]:
    params = dict(cfg.params)
    if cfg.reasoning_effort:
        params["reasoning_effort"] = cfg.reasoning_effort
    if cfg.max_tokens is not None:
        params["max_tokens"] = cfg.max_tokens
    return params


async def call_judge[T: BaseModel](
    cfg: JudgeSettings,
    *,
    api_key: str | None,
    system_prompt: str,
    user_prompt: str,
    output_type: type[T],
    session_id: str | None = None,
    evaluator_name: str,
    model: str | None = None,
) -> tuple[T, JudgeUsage]:
    if cfg.base_url is None:
        raise ValueError(f"judge provider {cfg.provider} is called by the evalkit server")
    usage = JudgeUsage()
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    for attempt in range(2):
        response = await litellm.acompletion(
            **{
                **build_judge_params(cfg),
                "model": f"{cfg.api_type or 'openai'}/{model or cfg.model}",
                "api_base": cfg.base_url,
                "api_key": api_key or KEYLESS,
                "messages": messages,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": output_type.__name__,
                        "schema": output_type.model_json_schema(),
                    },
                },
                "extra_headers": judge_headers(session_id, evaluator_name),
                "drop_params": True,
                "timeout": 300,
            }
        )
        usage.input_tokens += response.usage.prompt_tokens or 0
        usage.output_tokens += response.usage.completion_tokens or 0
        content = response.choices[0].message.content or ""
        try:
            return output_type.model_validate_json(content), usage
        except ValidationError as exc:
            if attempt == 1:
                raise
            messages = messages + [
                {"role": "assistant", "content": content},
                {
                    "role": "user",
                    "content": "Your previous response was not valid JSON for the "
                    f"required schema: {exc.errors()[0]['msg']}. "
                    "Respond again with only the corrected JSON object.",
                },
            ]
    raise AssertionError("unreachable")
