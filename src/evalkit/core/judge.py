import asyncio
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import litellm
import openai
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from pydantic import BaseModel, ValidationError

from evalkit.contracts.settings import JudgeSettings
from evalkit.core.endpoints import check_model_name

LOGGER = logging.getLogger(__name__)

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


def judge_headers(
    session_id: str | None, evaluator_name: str, tag: str = "eval-judge"
) -> dict[str, str]:
    headers = {"x-litellm-tags": f"{tag},evaluator:{evaluator_name}"}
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


TRY_SECONDS = 300
BUSY_STATUSES = frozenset({429, 529})
BUSY_WAIT_SECONDS = 20


async def _answer_or_none(sent: dict[str, Any]) -> Any | None:
    try:
        return await litellm.acompletion(**sent, timeout=TRY_SECONDS)
    except openai.APITimeoutError:
        raise
    except openai.APIError as exc:
        status = find_response_status(exc)
        if status is not None and status not in BUSY_STATUSES:
            raise
        LOGGER.warning("judge.no_answer status=%s error=%s", status, type(exc).__name__)
    if status is not None:
        await asyncio.sleep(BUSY_WAIT_SECONDS)
    return None


async def complete(api_type: str, request: dict[str, Any]) -> Any:
    client = (
        None if api_type in OPENAI_CLIENT_API_TYPES else AsyncHTTPHandler(follow_redirects=False)
    )
    sent = request if client is None else {**request, "client": client}
    try:
        answer = await _answer_or_none(sent)
        if answer is not None:
            return answer
        return await litellm.acompletion(**sent, timeout=TRY_SECONDS)
    except openai.APIError as exc:
        raise JudgeFailed(describe_failure(api_type, exc, request["api_base"])) from exc
    finally:
        if client is not None:
            await client.close()


def _request(
    cfg: JudgeSettings,
    *,
    api_key: str | None,
    model: str | None,
    messages: list[dict[str, Any]],
    session_id: str | None,
    evaluator_name: str,
    tag: str,
) -> dict[str, Any]:
    if cfg.base_url is None:
        raise ValueError(f"judge provider {cfg.provider} is called by the evalkit server")
    check_model_name(model or cfg.model)
    api_type = cfg.api_type or "openai"
    return {
        **build_judge_params(cfg),
        "model": f"{api_type}/{model or cfg.model}",
        "api_base": cfg.base_url,
        "api_key": api_key or KEYLESS,
        "messages": messages,
        "extra_headers": judge_headers(session_id, evaluator_name, tag),
        "drop_params": True,
        "max_retries": 0,
    }


def _count(usage: JudgeUsage, response: Any) -> None:
    usage.input_tokens += response.usage.prompt_tokens or 0
    usage.output_tokens += response.usage.completion_tokens or 0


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
    tag: str = "eval-judge",
    usage: JudgeUsage | None = None,
) -> tuple[T, JudgeUsage]:
    usage = usage if usage is not None else JudgeUsage()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": output_type.__name__, "schema": output_type.model_json_schema()},
    }
    for attempt in range(2):
        request = _request(
            cfg,
            api_key=api_key,
            model=model,
            messages=messages,
            session_id=session_id,
            evaluator_name=evaluator_name,
            tag=tag,
        )
        response = await complete(
            cfg.api_type or "openai", {**request, "response_format": response_format}
        )
        _count(usage, response)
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


SUBMIT_TOOL = "submit"
MAX_TOOL_STEPS = 40
MAX_LOOP_INPUT_TOKENS = 1_500_000
MAX_PLAIN_REPLIES = 3


@dataclass(frozen=True)
class JudgeTool:
    name: str
    description: str
    arguments: type[BaseModel]
    run: Callable[[Any], str]


class JudgeStopped(Exception):
    pass


def _tool_spec(name: str, description: str, arguments: type[BaseModel]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": arguments.model_json_schema(),
        },
    }


def _answer_call(tools: dict[str, JudgeTool], name: str, raw: str) -> str:
    tool = tools.get(name)
    if tool is None:
        return f"there is no tool named {name}: use one of {sorted([*tools, SUBMIT_TOOL])}"
    try:
        arguments = tool.arguments.model_validate_json(raw or "{}")
    except ValidationError as exc:
        return f"the arguments for {name} are not valid: {exc.errors()[0]['msg']}"
    return tool.run(arguments)


@dataclass(frozen=True)
class _Call:
    id: str
    name: str
    arguments: str


def _calls(message: Any, step: int) -> list[_Call]:
    calls: list[_Call] = []
    seen: set[str] = set()
    for i, call in enumerate(message.tool_calls or []):
        call_id = call.id if call.id and call.id not in seen else f"call_{step}_{i}"
        seen.add(call_id)
        calls.append(_Call(call_id, call.function.name, call.function.arguments or "{}"))
    return calls


def _assistant_message(content: str | None, calls: list[_Call]) -> dict[str, Any]:
    sent: dict[str, Any] = {"role": "assistant", "content": content}
    if not calls:
        return sent
    tool_calls = [
        {
            "id": call.id,
            "type": "function",
            "function": {"name": call.name, "arguments": call.arguments},
        }
        for call in calls
    ]
    return {**sent, "tool_calls": tool_calls}


_NUDGE = f"Call a tool, or {SUBMIT_TOOL} your verdicts."


def _nudged(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    last = messages[-1]
    if last["role"] != "user":
        return [*messages, {"role": "user", "content": _NUDGE}]
    if last["content"].endswith(_NUDGE):
        return messages
    return [*messages[:-1], {**last, "content": f"{last['content']}\n\n{_NUDGE}"}]


def _check_names(tools: Sequence[JudgeTool]) -> None:
    names = [tool.name for tool in tools]
    if SUBMIT_TOOL in names or len(set(names)) != len(names):
        raise ValueError(f"judge tool names must be unique and not {SUBMIT_TOOL}: {names}")


def _submitted[T: BaseModel](
    output_type: type[T], raw: str, check: Callable[[T], str | None] | None
) -> T | str:
    try:
        parsed = output_type.model_validate_json(raw)
    except ValidationError as exc:
        return f"the verdicts are not valid: {exc.errors()[0]['msg']}"
    problem = check(parsed) if check is not None else None
    return parsed if problem is None else f"the verdicts are not valid: {problem}"


def _answers[T: BaseModel](
    calls: list[_Call],
    tools: dict[str, JudgeTool],
    output_type: type[T],
    check: Callable[[T], str | None] | None,
) -> T | list[dict[str, Any]]:
    # checked before the other calls run: the judge wrote its verdicts without their results
    submitted = {
        call.id: _submitted(output_type, call.arguments, check)
        for call in calls
        if call.name == SUBMIT_TOOL
    }
    answers = [
        {
            "role": "tool",
            "tool_call_id": call.id,
            "content": submitted[call.id]
            if call.id in submitted
            else _answer_call(tools, call.name, call.arguments),
        }
        for call in calls
    ]
    accepted = [result for result in submitted.values() if not isinstance(result, str)]
    return accepted[0] if accepted else answers


async def call_judge_with_tools[T: BaseModel](
    cfg: JudgeSettings,
    *,
    api_key: str | None,
    system_prompt: str,
    user_prompt: str,
    tools: Sequence[JudgeTool],
    output_type: type[T],
    session_id: str | None = None,
    evaluator_name: str,
    usage: JudgeUsage | None = None,
    check: Callable[[T], str | None] | None = None,
    max_steps: int = MAX_TOOL_STEPS,
    max_input_tokens: int = MAX_LOOP_INPUT_TOKENS,
) -> tuple[T, JudgeUsage]:
    _check_names(tools)
    usage = usage if usage is not None else JudgeUsage()
    start = usage.input_tokens
    by_name = {tool.name: tool for tool in tools}
    specs = [_tool_spec(t.name, t.description, t.arguments) for t in tools]
    specs.append(_tool_spec(SUBMIT_TOOL, "Return the final verdicts.", output_type))
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    plain = 0
    for step in range(max_steps):
        read = usage.input_tokens - start
        if read > max_input_tokens:
            raise JudgeStopped(
                f"the judge read {read} input tokens without submitting its"
                f" verdicts, over the limit of {max_input_tokens}"
            )
        request = _request(
            cfg,
            api_key=api_key,
            model=None,
            messages=messages,
            session_id=session_id,
            evaluator_name=evaluator_name,
            tag="eval-judge",
        )
        response = await complete(
            cfg.api_type or "openai", {**request, "tools": specs, "tool_choice": "required"}
        )
        _count(usage, response)
        message = response.choices[0].message
        calls = _calls(message, step)
        if calls or message.content:
            messages = [*messages, _assistant_message(message.content, calls)]
        plain = 0 if calls else plain + 1
        if plain >= MAX_PLAIN_REPLIES:
            raise JudgeStopped(
                f"the judge answered {plain} times in a row without calling a tool: its"
                " provider or model may not support tool calling"
            )
        if not calls:
            messages = _nudged(messages)
            continue
        answered = _answers(calls, by_name, output_type, check)
        if not isinstance(answered, list):
            return answered, usage
        messages = [*messages, *answered]
    raise JudgeStopped(f"the judge did not submit its verdicts within {max_steps} steps")
