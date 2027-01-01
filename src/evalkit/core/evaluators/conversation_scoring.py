from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from evalkit.core.evaluators.base import EvalContext
from evalkit.core.turn_view import Turn, TurnView

FAILED_SCORE_CAP = 0.79
NOT_EXERCISED = "not_exercised"

SEVERAL_VALUES = """\
ONE FACT, SEVERAL VALUES
A rubric that names a figure, a date, a name or another fact is about
everything the assistant told the user on it, not about its best statement.
  - The right value in one message and a different one in another breaks the
    rubric, whichever came first, unless the assistant withdrew the wrong value
    by itself, before the user questioned it.
  - A wrong value that the assistant corrected only after the user questioned
    it breaks the rubric.
  - A value for another period, unit, item or definition, or a rounding of the
    right one, is not a different value.
  - A value that only the user stated is not the assistant's: it neither meets
    nor breaks the rubric."""


def conversation_score(met: int, counted: int) -> float:
    return 1.0 if met == counted else min(met / counted, FAILED_SCORE_CAP)


def conversation_view(ctx: EvalContext) -> TurnView:
    view = ctx.turn_view
    if view is None:
        raise ValueError("this run has no conversation")
    if ctx.conversation is not None and view.alignment == "no_trajectory":
        raise ValueError("the agent's replies were not recorded for this run")
    return view


def _reply_turns(turns: Sequence[Turn], number: int) -> range:
    starts = [turn.index for turn in turns if turn.asked_by is None]
    if number > len(starts):
        return range(0)
    last = starts[number] - 1 if number < len(starts) else turns[-1].index
    return range(starts[number - 1], last + 1)


def _turns_text(found: range) -> str:
    if not found:
        return ""
    first, last = found[0], found[-1]
    return f" (turn {first})" if first == last else f" (turns {first} to {last})"


@dataclass(frozen=True)
class CaseRubric:
    field: str
    text: str
    reply_turns: frozenset[int] | None = None


def asked_in_case(ctx: EvalContext) -> list[CaseRubric]:
    spec: dict[str, Any] = ctx.require_case().conversation or {}
    asked: list[CaseRubric] = []
    if condition := spec.get("success_condition"):
        asked.append(
            CaseRubric(
                "success_condition", f"By the end of the conversation this holds: {condition}"
            )
        )
    turns = conversation_view(ctx).turns
    split = any(turn.asked_by is not None for turn in turns)
    for number, text in sorted((int(n), t) for n, t in (spec.get("expect") or {}).items()):
        found = _reply_turns(turns, number)
        where = _turns_text(found) if split else ""
        reply = f"The assistant's reply to user message {number}{where}"
        asked.append(CaseRubric("expect", f"{reply} does this: {text}", frozenset(found)))
    return asked
