import json
import re
from typing import Any

import httpx
import httpx2
import litellm
import openai
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from pydantic import BaseModel, ValidationError

from evalkit.contracts.settings import JudgeSettings
from evalkit.core.endpoints import (
    BlockedEndpoint,
    EndpointRule,
    check_judge_base_url,
    check_model_name,
)
from evalkit.core.guarded import GuardedHttpxTransport, GuardedTransport, judge_trusted

KEYLESS = "none"

OPENAI_CLIENT_API_TYPES = frozenset(
    {
        "openai",
        "litellm_proxy",
        "vercel_ai_gateway",
        "azure",
        "lm_studio",
        "deepinfra",
        "cerebras",
        "perplexity",
    }
)


def configure_litellm() -> None:
    litellm.suppress_debug_info = True
    litellm.aclient_session = httpx.AsyncClient(follow_redirects=False)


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


HIDDEN_BASE_URL = "<base URL>"
PROVIDER_MESSAGE = re.compile(r'"message":\s*"((?:[^"\\]|\\.)*)"')


class JudgeFailed(Exception):
    pass


def find_blocked(exc: BaseException) -> BlockedEndpoint | None:
    seen = exc.__cause__ or exc.__context__
    while seen is not None:
        if isinstance(seen, BlockedEndpoint):
            return seen
        seen = seen.__cause__ or seen.__context__
    return None


def find_response_status(exc: BaseException) -> int | None:
    seen = exc.__cause__ or exc.__context__
    while seen is not None:
        if isinstance(seen, httpx.HTTPStatusError | openai.APIStatusError):
            return seen.response.status_code
        seen = seen.__cause__ or seen.__context__
    return None


def hide_base_url(message: str, base_url: str) -> str:
    url = httpx.URL(base_url)
    named = (part for part in (url.netloc.decode(), url.host) if "." in part or ":" in part)
    parts = {base_url.rstrip("/"), *named}
    for part in sorted(parts - {""}, key=len, reverse=True):
        message = message.replace(part, HIDDEN_BASE_URL)
    return message


def describe_failure(api_type: str, exc: openai.APIError, base_url: str) -> str:
    return hide_base_url(explain_failure(api_type, exc), base_url)


def explain_failure(api_type: str, exc: openai.APIError) -> str:
    refused = find_blocked(exc)
    if refused is not None:
        return f"the judge could not reach its {api_type} endpoint: {refused}"
    status = find_response_status(exc)
    if status is not None and 300 <= status < 400:
        return (
            f"the judge's {api_type} endpoint answered {status}, a redirect; the judge does "
            "not follow redirects, so set the LLM provider's base URL to the final address"
        )
    detail = str(exc).split(" - ", 1)[-1].strip()
    found = PROVIDER_MESSAGE.search(detail)
    message = json.loads(f'"{found.group(1)}"') if found else detail or "no message"
    if status is None:
        return f"the judge could not reach its {api_type} endpoint: {message}"
    return f"the judge's {api_type} endpoint answered {status}: {message}"


def guarded_client(
    api_type: str, request: dict[str, Any], rule: EndpointRule
) -> AsyncHTTPHandler | openai.AsyncOpenAI:
    base_url: str = request["api_base"]
    trusted = judge_trusted(rule, base_url)
    if api_type not in OPENAI_CLIENT_API_TYPES:
        return AsyncHTTPHandler(
            transport=GuardedHttpxTransport(rule, trusted=trusted), follow_redirects=False
        )
    http = httpx2.AsyncClient(
        transport=GuardedTransport(rule, trusted=trusted), follow_redirects=False
    )
    if api_type == "azure":
        return openai.AsyncAzureOpenAI(
            api_key=request["api_key"],
            azure_endpoint=base_url,
            api_version=request.get("api_version") or litellm.AZURE_DEFAULT_API_VERSION,
            http_client=http,
            max_retries=0,
        )
    return openai.AsyncOpenAI(
        api_key=request["api_key"], base_url=base_url, http_client=http, max_retries=0
    )


def judge_client(
    api_type: str, request: dict[str, Any], rule: EndpointRule | None
) -> AsyncHTTPHandler | openai.AsyncOpenAI | None:
    if rule is not None:
        return guarded_client(api_type, request, rule)
    if api_type in OPENAI_CLIENT_API_TYPES:
        return None
    return AsyncHTTPHandler(follow_redirects=False)


async def complete(api_type: str, request: dict[str, Any], rule: EndpointRule | None) -> Any:
    client = judge_client(api_type, request, rule)
    try:
        if client is None:
            return await litellm.acompletion(**request)
        return await litellm.acompletion(**request, client=client)
    except openai.APIError as exc:
        raise JudgeFailed(describe_failure(api_type, exc, request["api_base"])) from exc
    finally:
        if client is not None:
            await client.close()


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
    rule: EndpointRule | None = None,
) -> tuple[T, JudgeUsage]:
    if cfg.base_url is None:
        raise ValueError(f"judge provider {cfg.provider} is called by the evalkit server")
    check_model_name(model or cfg.model)
    if rule is not None:
        check_judge_base_url(cfg.base_url, rule)
    usage = JudgeUsage()
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    api_type = cfg.api_type or "openai"
    for attempt in range(2):
        response = await complete(
            api_type,
            {
                **build_judge_params(cfg),
                "model": f"{api_type}/{model or cfg.model}",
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
                "max_retries": 0,
            },
            rule,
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
