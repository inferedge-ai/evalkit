from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import inspect
import json
import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from evalkit.contracts.harness import Accepts, Capabilities, Limits, Provides, answer_text
from evalkit.contracts.notes import API_TYPES
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.evaluators.base import (
    BUILTIN_EVALUATORS,
    PASS_THRESHOLD,
    EvalContext,
    execute,
    label_from_score,
)
from evalkit.core.judge import configure_litellm
from evalkit.core.python_eval import PythonEvaluator
from evalkit.core.runner import custom_eval_case, score_extension_evaluator
from evalkit.sdk.runner import RunResult
from evalkit.store.base import CaseView, ScoreRow

_DEFAULT_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "openrouter": "https://openrouter.ai/api/v1",
}

LOGGER = logging.getLogger(__name__)

DEFAULT_CAPABILITIES = Capabilities(
    contract_version="v1",
    agent="in_memory_agent",
    provides=Provides(trajectory=False, tool_calls=False, token_usage=False),
    accepts=Accepts(files=False, model_override=False, file_urls=False, stop=False),
    limits=Limits(max_concurrent_runs=4),
)


def _normalize_answer_rubrics(rubrics: Sequence[str | dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in rubrics:
        entry = {"rubric": item} if isinstance(item, str) else dict(item)
        entry.setdefault("type", "factual_retrieval")
        normalized.append(entry)
    return normalized


class InMemoryCase(BaseModel):
    """A test case for the in-memory evaluator."""

    id: str | None = None
    input: Any
    expected: str | dict[str, Any] | None = None
    rubrics: list[str | dict[str, Any]] = Field(default_factory=list)
    evaluators: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)


@dataclass
class CaseResult:
    """The outcome of evaluating a single case."""

    case_id: str
    input: Any
    answer: str | None
    output: dict[str, Any] | None
    duration_ms: int
    scores: list[ScoreRow]
    error: str | None = None
    expected: Any = None
    rubrics: list[str | dict[str, Any]] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        if self.error:
            return False
        eval_scores = [
            s.score
            for s in self.scores
            if s.score is not None and getattr(s, "kind", "evaluator") == "evaluator"
        ]
        has_error_score = any(s.label == "error" or s.error for s in self.scores)
        if has_error_score:
            return False
        return all(s >= PASS_THRESHOLD for s in eval_scores) if eval_scores else True


@dataclass
class EvaluationReport:
    """Aggregated evaluation results for a batch of cases."""

    results: list[CaseResult]
    wall_ms: int

    @property
    def total_cases(self) -> int:
        return len(self.results)

    @property
    def passed_cases(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def failed_cases(self) -> int:
        return self.total_cases - self.passed_cases

    @property
    def pass_rate(self) -> float:
        return (self.passed_cases / self.total_cases) if self.total_cases else 0.0

    @property
    def avg_duration_ms(self) -> float:
        return (
            sum(r.duration_ms for r in self.results) / self.total_cases if self.total_cases else 0.0
        )

    def show(self) -> None:
        """Print a formatted summary table to standard output."""
        print(self._format_table())

    def _format_table(self) -> str:
        lines: list[str] = []
        header = f"{'Case ID':<20} {'Evaluator':<22} {'Score':<8} {'Label':<8} {'Time':<8}"
        sep = "-" * len(header)
        lines.append(sep)
        lines.append(header)
        lines.append(sep)

        for res in self.results:
            dur = f"{res.duration_ms}ms"
            if res.error:
                lines.append(f"{res.case_id:<20} {'<error>':<22} {'0.00':<8} {'fail':<8} {dur:<8}")
                lines.append(f"  Error: {res.error}")
                continue

            if not res.scores:
                lines.append(
                    f"{res.case_id:<20} {'<no-evaluators>':<22} {'-':<8} {'-':<8} {dur:<8}"
                )
                continue

            first = True
            for score in res.scores:
                case_col = res.case_id if first else ""
                time_col = dur if first else ""
                score_str = f"{score.score:.2f}" if score.score is not None else "-"
                label_str = score.label or "-"
                lines.append(
                    f"{case_col:<20} {score.name:<22} {score_str:<8} {label_str:<8} {time_col:<8}"
                )
                if score.explanation and score.label in ("fail", "warn"):
                    lines.append(f"  Note ({score.name}): {score.explanation}")
                first = False

        lines.append(sep)
        lines.append(
            f"Summary: {self.passed_cases}/{self.total_cases} passed ({self.pass_rate * 100:.1f}%) "
            f"| Total wall time: {self.wall_ms}ms | Avg case time: {self.avg_duration_ms:.1f}ms"
        )
        lines.append(sep)
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        """Convert the report to a JSON-serializable dictionary."""
        return {
            "summary": {
                "total_cases": self.total_cases,
                "passed_cases": self.passed_cases,
                "failed_cases": self.failed_cases,
                "pass_rate": self.pass_rate,
                "wall_ms": self.wall_ms,
                "avg_duration_ms": self.avg_duration_ms,
            },
            "cases": [
                {
                    "case_id": r.case_id,
                    "input": r.input,
                    "answer": r.answer,
                    "output": r.output,
                    "duration_ms": r.duration_ms,
                    "passed": r.passed,
                    "error": r.error,
                    "scores": [s.model_dump() for s in r.scores],
                }
                for r in self.results
            ],
        }

    def to_dataframe(self) -> Any:
        """Convert results to a pandas DataFrame (requires pandas)."""
        try:
            import pandas as pd
        except ImportError as exc:
            msg = "pandas is required for to_dataframe(). Install it with 'pip install pandas'."
            raise ImportError(msg) from exc

        rows: list[dict[str, Any]] = []
        for r in self.results:
            for s in r.scores:
                rows.append(
                    {
                        "case_id": r.case_id,
                        "evaluator": s.name,
                        "score": s.score,
                        "label": s.label,
                        "duration_ms": r.duration_ms,
                        "passed": r.passed,
                        "error": r.error,
                    }
                )
        return pd.DataFrame(rows)

    def export_suite(self, output_dir: str | Path) -> None:
        """Export cases into standard evalkit suite YAML files on disk.

        Args:
            output_dir: The directory where `cases.yaml` will be created.
        """
        target = Path(output_dir)
        target.mkdir(parents=True, exist_ok=True)
        cases_yaml_path = target / "cases.yaml"

        suite_cases: list[dict[str, Any]] = []
        for r in self.results:
            case_dict: dict[str, Any] = {
                "id": r.case_id,
                "input": r.input if isinstance(r.input, dict) else {"question": str(r.input)},
            }
            if r.expected is not None:
                case_dict["expected"] = (
                    r.expected if isinstance(r.expected, dict) else {"answer": str(r.expected)}
                )
            if r.rubrics:
                case_dict["evaluators"] = {
                    "output": {"answer_rubrics": {"rubrics": _normalize_answer_rubrics(r.rubrics)}}
                }
            suite_cases.append(case_dict)

        content = {"cases": suite_cases}
        try:
            import yaml

            cases_yaml_path.write_text(yaml.dump(content, sort_keys=False))
        except ImportError:
            cases_yaml_path.write_text(json.dumps(content, indent=2))


def _resolve_judge(judge: str | JudgeSettings | None) -> tuple[JudgeSettings | None, str | None]:
    if judge is None:
        return None, None
    if isinstance(judge, JudgeSettings):
        if judge.provider is not None:
            raise ValueError(
                "in-memory evaluation has no server; pass a Judge with base_url=... "
                "or a model string"
            )
        return judge, judge.api_key
    if isinstance(judge, str):
        api_type: str | None = None
        model = judge
        if "/" in judge:
            prefix, rest = judge.split("/", 1)
            if prefix in API_TYPES and rest:
                api_type = prefix
                model = rest
        env_prefix = (api_type or "openai").upper()
        api_key = os.environ.get(f"{env_prefix}_API_KEY") or os.environ.get("LLM_API_KEY")
        base_url = (
            os.environ.get(f"{env_prefix}_BASE_URL")
            or os.environ.get("LLM_BASE_URL")
            or _DEFAULT_BASE_URLS.get(api_type or "openai")
        )
        if base_url is None:
            raise ValueError(
                f"cannot determine base_url for judge {judge!r}; set {env_prefix}_BASE_URL "
                "or LLM_BASE_URL, or pass Judge(base_url=..., api_type=..., model=..., api_key=...)"
            )
        return (
            JudgeSettings(
                base_url=base_url,
                api_type=api_type,
                model=model,
                api_key=api_key,
                max_tokens=None,
            ),
            api_key,
        )
    raise TypeError(f"judge must be a str or JudgeSettings, got {type(judge).__name__}")


def _validate_evaluators(evaluators: Sequence[str | PythonEvaluator] | None) -> None:
    if not evaluators:
        return
    for ev in evaluators:
        if isinstance(ev, str):
            if ev not in BUILTIN_EVALUATORS:
                available = ", ".join(sorted(BUILTIN_EVALUATORS))
                raise ValueError(f"unknown evaluator {ev!r}; available built-ins: {available}")
        elif not isinstance(ev, PythonEvaluator):
            raise TypeError(f"evaluator must be str or PythonEvaluator, got {type(ev).__name__}")


def _normalize_case(
    raw: dict[str, Any] | InMemoryCase | str,
    index: int,
    default_evaluators: Sequence[str | PythonEvaluator] | None,
) -> tuple[InMemoryCase, CaseView]:
    if isinstance(raw, str):
        case = InMemoryCase(id=f"case-{index + 1}", input=raw)
    elif isinstance(raw, InMemoryCase):
        case = raw.model_copy(deep=True)
    elif isinstance(raw, dict):
        case = InMemoryCase.model_validate(raw)
    else:
        raise TypeError(f"case must be str, dict, or InMemoryCase, got {type(raw).__name__}")

    case_id = case.id or f"case-{index + 1}"
    case.id = case_id

    case_input: dict[str, Any] = (
        copy.deepcopy(case.input) if isinstance(case.input, dict) else {"question": str(case.input)}
    )
    case_expected: dict[str, Any] | None = None
    if case.expected is not None:
        case_expected = (
            copy.deepcopy(case.expected)
            if isinstance(case.expected, dict)
            else {"answer": str(case.expected)}
        )

    configured_evaluators: dict[str, Any] = copy.deepcopy(case.evaluators)
    output_cfg = configured_evaluators.setdefault("output", {})
    if case.rubrics and "answer_rubrics" not in output_cfg:
        output_cfg["answer_rubrics"] = {"rubrics": _normalize_answer_rubrics(case.rubrics)}

    if default_evaluators:
        for ev in default_evaluators:
            if isinstance(ev, PythonEvaluator):
                configured_evaluators.setdefault("custom", {}).setdefault(ev.name, {})
                continue
            cfg = output_cfg.setdefault(ev, {})
            if ev == "answer_rubrics":
                if cfg.get("rubrics"):
                    cfg["rubrics"] = _normalize_answer_rubrics(cfg["rubrics"])
                elif case.expected:
                    exp_text = (
                        case.expected
                        if isinstance(case.expected, str)
                        else json.dumps(case.expected)
                    )
                    cfg["rubrics"] = _normalize_answer_rubrics([f"Matches expected: {exp_text}"])
                else:
                    cfg["rubrics"] = _normalize_answer_rubrics(
                        ["Answers the input question appropriately."]
                    )
            elif ev == "max_response_time":
                cfg.setdefault("max_seconds", 30.0)
            elif ev == "presentation_judge":
                cfg.setdefault("rubrics", [{"rubric": "Answer is clear and well presented"}])

    view = CaseView(
        case_ref=index + 1,
        case_id=case_id,
        content_hash="in_memory",
        input=case_input,
        expected=case_expected,
        evaluators=configured_evaluators,
        effective_evaluators=configured_evaluators,
        tags=case.tags,
        split_tags=case.tags,
        files=[],
    )
    return case, view


async def _invoke_agent(
    agent: Callable[..., Any], case_input: Any
) -> tuple[str | None, dict[str, Any] | None]:
    if inspect.iscoroutinefunction(agent):
        res = await agent(case_input)
    else:
        res = await asyncio.to_thread(agent, case_input)
        if inspect.isawaitable(res):
            res = await res

    if isinstance(res, RunResult):
        return res.answer, res.output
    if isinstance(res, str):
        return res, None
    if isinstance(res, dict):
        return None, res
    return str(res) if res is not None else None, None


async def _eval_one(
    agent: Callable[..., Any],
    case_raw: dict[str, Any] | InMemoryCase | str,
    index: int,
    evaluators: Sequence[str | PythonEvaluator] | None,
    judge_cfg: JudgeSettings | None,
    judge_api_key: str | None,
    semaphore: asyncio.Semaphore,
) -> CaseResult:
    async with semaphore:
        case, view = _normalize_case(case_raw, index, evaluators)
        clock = time.monotonic()
        answer: str | None = None
        output: dict[str, Any] | None = None
        error: str | None = None

        try:
            if isinstance(case.input, dict):
                raw_input = case.input.get("question", case.input)
            else:
                raw_input = case.input
            answer, output = await _invoke_agent(agent, raw_input)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"

        wall_ms = int((time.monotonic() - clock) * 1000)

        scores: list[ScoreRow] = []
        if error is None:
            resolved_answer = answer_text(answer, output) if output is not None else answer or ""
            ctx = EvalContext(
                case=view,
                answer=resolved_answer,
                output=output,
                trajectory_view=None,
                wall_ms=wall_ms,
                judge_cfg=judge_cfg,
                judge_api_key=judge_api_key,
            )

            # 1. Built-in evaluators
            output_evals = view.effective_evaluators.get("output", {})
            for name, config in output_evals.items():
                if name in BUILTIN_EVALUATORS:
                    ev = BUILTIN_EVALUATORS[name]
                    try:
                        scores.extend(await execute(ev, ctx, config, DEFAULT_CAPABILITIES))
                    except Exception as exc:
                        scores.append(
                            ScoreRow(name=name, score=None, label="error", error=str(exc))
                        )

            # 2. Custom Python evaluators passed in
            if evaluators:
                custom_cfg = view.effective_evaluators.get("custom", {})
                for custom_ev in evaluators:
                    if isinstance(custom_ev, PythonEvaluator):
                        ec = custom_eval_case(view, custom_cfg.get(custom_ev.name, {}))
                        rows = await score_extension_evaluator(
                            custom_ev, custom_ev.name, ctx, None, ec
                        )
                        for row in rows:
                            row.source = "code"
                            if row.label is None and row.score is not None:
                                row.label = (
                                    "info" if row.kind == "gauge" else label_from_score(row.score)
                                )
                        scores.extend(rows)

        return CaseResult(
            case_id=view.case_id,
            input=case.input,
            answer=answer,
            output=output,
            duration_ms=wall_ms,
            scores=scores,
            error=error,
            expected=case.expected,
            rubrics=case.rubrics,
        )


async def aevaluate(
    agent: Callable[..., Any],
    cases: Sequence[dict[str, Any] | InMemoryCase | str],
    *,
    evaluators: Sequence[str | PythonEvaluator] | None = None,
    judge: str | JudgeSettings | None = None,
    concurrency: int = 4,
) -> EvaluationReport:
    """Asynchronously evaluate an agent on a batch of test cases purely in-memory.

    Args:
        agent: The agent function (sync or async) accepting the case input.
        cases: A sequence of test cases as strings, dicts, or `InMemoryCase` objects.
        evaluators: Evaluator names (e.g. `'answer_rubrics'`, `'max_response_time'`)
            or custom `@evaluator` functions.
        judge: An LLM judge specification, either a model string (e.g. `'openai/gpt-4o-mini'`)
            or a `Judge` (`JudgeSettings`) object.
        concurrency: Maximum number of concurrent cases being evaluated.

    Returns:
        An `EvaluationReport` containing case results, scores, and summary metrics.
    """
    if concurrency < 1:
        raise ValueError("concurrency must be at least 1")
    _validate_evaluators(evaluators)
    judge_cfg, judge_api_key = _resolve_judge(judge)
    if judge_cfg is not None:
        configure_litellm()
    semaphore = asyncio.Semaphore(concurrency)
    clock = time.monotonic()

    tasks = [
        _eval_one(
            agent=agent,
            case_raw=case_raw,
            index=i,
            evaluators=evaluators,
            judge_cfg=judge_cfg,
            judge_api_key=judge_api_key,
            semaphore=semaphore,
        )
        for i, case_raw in enumerate(cases)
    ]

    results = await asyncio.gather(*tasks)
    wall_ms = int((time.monotonic() - clock) * 1000)
    return EvaluationReport(results=results, wall_ms=wall_ms)


def evaluate(
    agent: Callable[..., Any],
    cases: Sequence[dict[str, Any] | InMemoryCase | str],
    *,
    evaluators: Sequence[str | PythonEvaluator] | None = None,
    judge: str | JudgeSettings | None = None,
    concurrency: int = 4,
) -> EvaluationReport:
    """Evaluate an agent on test cases in-memory without database or server setup.

    Runs `agent` on each case, records output and execution duration, and evaluates
    against specified built-in and Python evaluators directly in RAM.

    Args:
        agent: The agent function (sync or async) accepting the case input.
        cases: A sequence of test cases as strings, dicts, or `InMemoryCase` objects.
        evaluators: Evaluator names (e.g. `'answer_rubrics'`, `'max_response_time'`)
            or custom `@evaluator` functions.
        judge: An LLM judge specification, either a model string (e.g. `'openai/gpt-4o-mini'`)
            or a `Judge` (`JudgeSettings`) object.
        concurrency: Maximum number of concurrent cases being evaluated.

    Returns:
        An `EvaluationReport` containing case results, scores, and summary metrics.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # Running in an existing event loop (e.g. Jupyter Notebook)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                lambda: asyncio.run(
                    aevaluate(
                        agent=agent,
                        cases=cases,
                        evaluators=evaluators,
                        judge=judge,
                        concurrency=concurrency,
                    )
                )
            )
            return future.result()
    else:
        return asyncio.run(
            aevaluate(
                agent=agent,
                cases=cases,
                evaluators=evaluators,
                judge=judge,
                concurrency=concurrency,
            )
        )
