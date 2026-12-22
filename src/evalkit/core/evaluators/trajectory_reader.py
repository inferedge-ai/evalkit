from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any

from evalkit.core.trajectory import message_text
from evalkit.core.turn_view import (
    MAIN,
    PlacedStep,
    Turn,
    TurnView,
    tool_call_views,
    user_line,
)

RESULT_CAP_CHARS = 20_000
PAGE_CHARS = 50_000
PREVIEW_CHARS = 300
SNIPPET_CHARS = 200
MAX_HITS = 20
MAX_QUERY_CHARS = 200
UNPLACED_TURN = 0
STEPS_MISSING = "the steps and tool calls of this turn were not recorded"
_SUBAGENTS_ONLY = "the steps outside turns are all subagent steps, which this case leaves out"


def cut(text: str, limit: int | None = None) -> str:
    limit = RESULT_CAP_CHARS if limit is None else limit
    if len(text) <= limit:
        return text
    return f"{text[:limit]} [cut at {limit} characters]"


def kept(steps: Iterable[PlacedStep], *, include_subagents: bool) -> list[PlacedStep]:
    return [s for s in steps if include_subagents or s.agent == MAIN]


def step_lines(
    turn: int | None, placed: PlacedStep, *, message: bool, result_cap: int | None = None
) -> list[dict[str, Any]]:
    label = f"{placed.agent}:{placed.step.step_id}"
    lines: list[dict[str, Any]] = []
    text = message_text(placed.step.message)
    if message and text.strip():
        lines.append({"turn": turn, "step": label, "source": placed.step.source, "message": text})
    if placed.step.reasoning_content:
        lines.append({"turn": turn, "step": label, "reasoning": placed.step.reasoning_content})
    for call in tool_call_views([placed]):
        line: dict[str, Any] = {"turn": turn, "step": label, "tool": call.name, "args": call.args}
        line["result"] = None if call.result_text is None else cut(call.result_text, result_cap)
        if call.is_error:
            line["error"] = True
        lines.append(line)
    return lines


def turn_lines(
    turn: Turn, *, include_subagents: bool, result_cap: int | None = None
) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = [user_line(turn)]
    if not turn.steps_recorded:
        lines.append({"turn": turn.index, "note": STEPS_MISSING})
    for placed in kept(turn.steps, include_subagents=include_subagents):
        lines += step_lines(turn.index, placed, message=placed.agent != MAIN, result_cap=result_cap)
    lines += [{"turn": turn.index, "role": "assistant", "content": t} for t in turn.shown]
    return lines


def unplaced_lines(
    view: TurnView, *, include_subagents: bool, result_cap: int | None = None
) -> list[dict[str, Any]]:
    steps = kept(view.unassigned_steps, include_subagents=include_subagents)
    return [
        line
        for placed in steps
        for line in step_lines(None, placed, message=True, result_cap=result_cap)
    ]


def _tool_counts(steps: Sequence[PlacedStep]) -> dict[str, int]:
    return dict(Counter(call.name for call in tool_call_views(steps)))


def list_turns(view: TurnView, *, include_subagents: bool, page: int = 1) -> str:
    lines: list[dict[str, Any]] = [
        {"history": True, "role": m.role, "content": cut(m.content, PREVIEW_CHARS)}
        for m in view.history
    ]
    for turn in view.turns:
        steps = kept(turn.steps, include_subagents=include_subagents)
        lines.append(
            {
                "turn": turn.index,
                "user": cut(turn.user, PREVIEW_CHARS),
                "steps": len(steps),
                "tools": _tool_counts(steps),
                "shown": cut("\n".join(turn.shown), PREVIEW_CHARS),
            }
        )
    unplaced = kept(view.unassigned_steps, include_subagents=include_subagents)
    if unplaced:
        lines.append(
            {
                "turn": UNPLACED_TURN,
                "note": "steps that could not be placed in a turn",
                "steps": len(unplaced),
                "tools": _tool_counts(unplaced),
            }
        )
    return _page(lines, page)


def open_history(view: TurnView, *, page: int = 1) -> str:
    if not view.history:
        return "there is no earlier conversation"
    lines = [{"history": True, "role": m.role, "content": m.content} for m in view.history]
    return _page(lines, page)


def open_turn(view: TurnView, index: int, *, include_subagents: bool, page: int = 1) -> str:
    if index == UNPLACED_TURN:
        if not view.unassigned_steps:
            return "every step was placed in a turn"
        lines = unplaced_lines(view, include_subagents=include_subagents)
        return _page(lines, page) if lines else _SUBAGENTS_ONLY
    found = next((turn for turn in view.turns if turn.index == index), None)
    if found is None:
        return f"turn {index} does not exist: the turns are 1 to {len(view.turns)}"
    return _page(turn_lines(found, include_subagents=include_subagents), page)


def search_results(view: TurnView, text: str, *, include_subagents: bool) -> str:
    query = text.strip()
    if not query:
        return "give the text to search for"
    if len(query) > MAX_QUERY_CHARS:
        return f"the search text is limited to {MAX_QUERY_CHARS} characters"
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    placed = [(turn.index, s) for turn in view.turns for s in turn.steps]
    placed += [(UNPLACED_TURN, s) for s in view.unassigned_steps]
    hits: list[dict[str, Any]] = []
    total = 0
    for turn, step in placed:
        if include_subagents or step.agent == MAIN:
            for call in tool_call_views([step]):
                for match in pattern.finditer(call.result_text or ""):
                    total += 1
                    if len(hits) < MAX_HITS:
                        hits.append(_hit(turn, step, call.name, call.result_text or "", match))
    header = {"search": query, "hits": total, "shown": len(hits)}
    lines = [header, *hits]
    if total > len(hits):
        lines.append({"note": "more hits than shown: search a longer phrase or open the turn"})
    return "\n".join(json.dumps(line, ensure_ascii=False) for line in lines)


def _hit(
    turn: int, placed: PlacedStep, tool: str, result: str, match: re.Match[str]
) -> dict[str, Any]:
    start = max(0, match.start() - SNIPPET_CHARS)
    return {
        "turn": turn,
        "step": f"{placed.agent}:{placed.step.step_id}",
        "tool": tool,
        "at": match.start(),
        "snippet": result[start : match.end() + SNIPPET_CHARS],
    }


def _fit(line: dict[str, Any]) -> str:
    text = json.dumps(line, ensure_ascii=False)
    if len(text) <= PAGE_CHARS:
        return text
    fitted = {
        key: cut(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
        if isinstance(value, str | dict | list)
        else value
        for key, value in line.items()
    }
    return json.dumps(fitted, ensure_ascii=False)


def _page(lines: Sequence[dict[str, Any]], page: int) -> str:
    pages: list[list[str]] = [[]]
    size = 0
    for line in lines:
        text = _fit(line)
        if pages[-1] and size + len(text) > PAGE_CHARS:
            pages.append([])
            size = 0
        pages[-1].append(text)
        size += len(text) + 1
    if not 1 <= page <= len(pages):
        return f"page {page} does not exist: there are {len(pages)} pages"
    header = json.dumps({"page": page, "pages": len(pages)})
    return "\n".join([header, *pages[page - 1]])
