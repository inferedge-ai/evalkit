from __future__ import annotations

from dataclasses import replace
from typing import Any

from evalkit.core.conversation.record import MAX_MESSAGE_CHARS
from evalkit.core.evaluators.base import EvalContext
from evalkit.core.turn_view import TurnView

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
    if not view.turns or not view.turns[-1].shown:
        return view
    last = view.turns[-1]
    cut = last.shown[-1]
    if len(cut) != MAX_MESSAGE_CHARS or not ctx.answer.startswith(cut):
        return view
    whole = replace(last, shown=(*last.shown[:-1], ctx.answer))
    return replace(view, turns=(*view.turns[:-1], whole))


def _reply_turns(ctx: EvalContext, number: int) -> str:
    turns = conversation_view(ctx).turns
    starts = [turn.index for turn in turns if turn.asked_by is None]
    if number > len(starts) or len(starts) == len(turns):
        return ""
    first = starts[number - 1]
    last = starts[number] - 1 if number < len(starts) else turns[-1].index
    return f" (turn {first})" if first == last else f" (turns {first} to {last})"


def asked_in_case(ctx: EvalContext) -> list[tuple[str, str]]:
    spec: dict[str, Any] = ctx.require_case().conversation or {}
    asked: list[tuple[str, str]] = []
    if condition := spec.get("success_condition"):
        asked.append(
            ("success_condition", f"By the end of the conversation this holds: {condition}")
        )
    for number, text in sorted((int(n), t) for n, t in (spec.get("expect") or {}).items()):
        reply = f"The assistant's reply to user message {number}{_reply_turns(ctx, number)}"
        asked.append(("expect", f"{reply} does this: {text}"))
    return asked
