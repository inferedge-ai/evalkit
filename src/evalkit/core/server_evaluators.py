import os
from collections.abc import Collection, Iterable, Mapping
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, Field

from evalkit.contracts.conversation import SIMULATED_MODES
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.evaluators.base import BUILTIN_EVALUATORS, BuiltinEval
from evalkit.core.judge import JudgeUsage
from evalkit.core.python_eval import PythonEvaluator
from evalkit.store.base import CaseView, ScoreRow

SERVER_EVALUATOR_TIMEOUT_SECONDS = 900


class Location(StrEnum):
    LOCAL = "local"
    SERVER = "server"


class ServerScore(BaseModel):
    rows: list[ScoreRow]
    judge_usage: JudgeUsage = Field(default_factory=JudgeUsage)


class ServerEvaluationRequest(BaseModel):
    config: dict[str, Any] = Field(default_factory=dict)


class ExtensionEvaluatorInfo(BaseModel):
    name: str
    uses_judge: bool = False
    requires_trajectory: bool = False


class ServerEvaluators(Protocol):
    async def score(
        self, experiment_run_id: int, name: str, config: dict[str, Any]
    ) -> ServerScore: ...

    async def extension_evaluators(self) -> dict[str, ExtensionEvaluatorInfo]: ...


NEEDS_SERVER_JUDGE = (
    "this dataset needs a judge configured on the server: {name} is graded there, "
    "not with a judge you bring yourself"
)


def resolve_location(evaluator: BuiltinEval, judge: JudgeSettings | None) -> Location:
    if evaluator.local_only:
        return Location.LOCAL
    if evaluator.uses_judge and judge is not None and judge.base_url is not None:
        return Location.LOCAL
    return Location.SERVER


def configured_builtins(evaluators: dict) -> dict[str, dict]:
    configured: dict[str, dict] = {}
    for family in ("output", "trajectory", "conversation"):
        for name, config in (evaluators.get(family) or {}).items():
            if name in BUILTIN_EVALUATORS:
                configured[name] = config
    return configured


NO_EXTENSION_EVALUATORS: Mapping[str, PythonEvaluator] = {}


def judging_extension_evaluators(
    cases: Iterable[CaseView], extension_evaluators: Mapping[str, PythonEvaluator]
) -> list[str]:
    return sorted(
        {
            name
            for case in cases
            for name in case.effective_evaluators.get("custom") or {}
            if name in extension_evaluators and extension_evaluators[name].uses_judge
        }
    )


def judges_conversations(cases: Iterable[CaseView]) -> bool:
    return any(_judged(case.conversation) for case in cases if case.conversation)


def _judged(conversation: dict) -> bool:
    if conversation.get("user", {}).get("mode") in SIMULATED_MODES:
        return True
    return bool(conversation.get("stop_on_stuck") or conversation.get("expect"))


def needs_judge(
    cases: Iterable[CaseView],
    extension_evaluators: Mapping[str, PythonEvaluator] = NO_EXTENSION_EVALUATORS,
    shadowed: Collection[str] = (),
) -> bool:
    cases = list(cases)
    judging = [
        name
        for name in judging_extension_evaluators(cases, extension_evaluators)
        if name not in shadowed
    ]
    return any(
        any(
            BUILTIN_EVALUATORS[name].uses_judge
            for name in configured_builtins(case.effective_evaluators)
        )
        for case in cases
    ) or bool(judging)


def server_evaluator_timeout() -> float:
    return float(
        os.environ.get("EVALKIT_SERVER_EVALUATOR_TIMEOUT", SERVER_EVALUATOR_TIMEOUT_SECONDS)
    )
