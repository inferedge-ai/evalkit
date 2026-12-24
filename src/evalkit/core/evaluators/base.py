from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Literal

from evalkit.contracts.harness import Capabilities
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.conversation.record import ConversationRecord
from evalkit.core.conversation.transport import Message
from evalkit.core.judge import JudgeUsage
from evalkit.core.reliability import PASS_THRESHOLD
from evalkit.core.trajectory import RunMetrics, TrajectoryView
from evalkit.core.turn_view import (
    NO_USER_FACING_TOOLS,
    TurnView,
    UserFacingTools,
    build_turn_view,
)
from evalkit.store.base import CaseView, ScoreRow

__all__ = ["PASS_THRESHOLD"]
WARN_THRESHOLD = 0.5


def label_from_score(score: float) -> str:
    if score >= PASS_THRESHOLD:
        return "pass"
    if score >= WARN_THRESHOLD:
        return "warn"
    return "fail"


# score=None excludes skipped evaluators from aggregates — returning 1.0 would
# inflate the overall score.
def neutral_skip(name: str, reason: str = "capability not provided") -> ScoreRow:
    return ScoreRow(name=name, score=None, label="skip", explanation=reason)


@dataclass
class EvalContext:
    case: CaseView | None
    answer: str
    trajectory_view: TrajectoryView | None
    wall_ms: int
    judge_cfg: JudgeSettings | None
    metrics: RunMetrics | None = None
    session_id: str | None = None
    cost_map: dict[str, Any] = field(default_factory=dict)
    judge_usage: JudgeUsage = field(default_factory=JudgeUsage)
    output: dict[str, Any] | None = None
    judge_api_key: str | None = None
    conversation: ConversationRecord | None = None
    user_facing: UserFacingTools = NO_USER_FACING_TOOLS
    messages_view: TrajectoryView | None = None

    @cached_property
    def turn_view(self) -> TurnView | None:
        return self.turns_as_sent(self.user_facing)

    def turns_as_sent(self, tools: UserFacingTools = NO_USER_FACING_TOOLS) -> TurnView | None:
        """Without `tools`, one turn for each user message of the conversation record."""
        spec = (self.case.conversation if self.case else None) or {}
        history = [Message.model_validate(message) for message in spec.get("history") or []]
        view = self.trajectory_view or self.messages_view
        return build_turn_view(self.conversation, view, tools, history)

    def require_case(self) -> CaseView:
        if self.case is None:
            raise ValueError("this run has no case")
        return self.case

    def require_judge(self) -> JudgeSettings:
        if self.judge_cfg is None:
            raise ValueError("this experiment has no judge")
        return self.judge_cfg

    def record_judge_usage(self, usage: JudgeUsage) -> None:
        self.judge_usage.input_tokens += usage.input_tokens
        self.judge_usage.output_tokens += usage.output_tokens


EvalFn = Callable[[EvalContext, dict[str, Any]], Awaitable[list[ScoreRow]]]


@dataclass(frozen=True)
class BuiltinEval:
    name: str
    fn: EvalFn
    requires: frozenset[str]
    kind: Literal["evaluator", "gauge"]
    emits: tuple[str, ...]
    uses_judge: bool = False
    local_only: bool = False


BUILTIN_EVALUATORS: dict[str, BuiltinEval] = {}
BUILTIN_GAUGES: dict[str, BuiltinEval] = {}


def builtin_evaluator(
    name: str,
    requires: set[str] | None = None,
    emits: tuple[str, ...] | None = None,
    uses_judge: bool = False,
    local_only: bool = False,
):
    def decorate(fn: EvalFn) -> EvalFn:
        BUILTIN_EVALUATORS[name] = BuiltinEval(
            name=name,
            fn=fn,
            requires=frozenset(requires or set()),
            kind="evaluator",
            emits=emits or (name,),
            uses_judge=uses_judge,
            local_only=local_only,
        )
        return fn

    return decorate


def builtin_gauge(name: str, requires: set[str] | None = None):
    def decorate(fn: EvalFn) -> EvalFn:
        BUILTIN_GAUGES[name] = BuiltinEval(
            name=name, fn=fn, requires=frozenset(requires or set()), kind="gauge", emits=(name,)
        )
        return fn

    return decorate


def gate(evaluator: BuiltinEval, capabilities: Capabilities) -> bool:
    return all(getattr(capabilities.provides, flag, False) for flag in evaluator.requires)


async def execute(
    evaluator: BuiltinEval,
    ctx: EvalContext,
    config: dict[str, Any],
    capabilities: Capabilities,
) -> list[ScoreRow]:
    if not gate(evaluator, capabilities):
        missing = sorted(
            flag for flag in evaluator.requires if not getattr(capabilities.provides, flag, False)
        )
        row = neutral_skip(evaluator.name, f"harness does not provide: {', '.join(missing)}")
        if evaluator.kind == "gauge":
            row.kind = "gauge"
            row.label = "info"
        return [row]
    rows = await evaluator.fn(ctx, config)
    for row in rows:
        if evaluator.kind == "gauge":
            row.kind = "gauge"
            row.label = row.label or "info"
        elif row.label is None and row.score is not None:
            row.label = label_from_score(row.score)
    return rows
