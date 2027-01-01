from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from evalkit.contracts.atif import Step
from evalkit.core.conversation.trajectory_merge import parse_stamp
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
SYSTEM_CAP_CHARS = 2_000
PAGE_CHARS = 50_000
PREVIEW_CHARS = 300
LABEL_CHARS = 300
SNIPPET_CHARS = 200
MAX_HITS = 20
MAX_QUERY_CHARS = 200
UNPLACED_TURN = 0
STEPS_MISSING = "the steps and tool calls of this turn were not recorded"
Page = list[dict[str, Any]]
_SUBAGENTS_ONLY = "the steps outside turns are all subagent steps, which this case leaves out"


def cut(text: str, limit: int | None = None) -> str:
    limit = RESULT_CAP_CHARS if limit is None else limit
    if len(text) <= limit:
        return text
    return f"{text[:limit]} [cut at {limit} characters]"


def kept(steps: Iterable[PlacedStep], *, include_subagents: bool) -> list[PlacedStep]:
    return [s for s in steps if include_subagents or s.agent == MAIN]


def _args(args: Any, cap: int | None) -> Any:
    if cap is None or len(text := json.dumps(args, ensure_ascii=False)) <= cap:
        return args
    return cut(text, cap)


def _first_stamp(steps: Iterable[PlacedStep]) -> datetime | None:
    stamps = (parse_stamp(placed.step.timestamp) for placed in steps)
    return min((stamp for stamp in stamps if stamp is not None), default=None)


def clock_start(view: TurnView) -> datetime | None:
    """From the steps alone: the runner's clock may differ from the agent's."""
    return _first_stamp([*(s for turn in view.turns for s in turn.steps), *view.unassigned_steps])


def _at(moment: datetime | None, start: datetime | None) -> dict[str, Any]:
    if moment is None or start is None:
        return {}
    return {"at": round((moment - start).total_seconds(), 1)}


def _step_at(step: Step, start: datetime | None) -> dict[str, Any]:
    return _at(parse_stamp(step.timestamp), start)


def step_lines(
    turn: int | None,
    placed: PlacedStep,
    *,
    message: bool,
    result_cap: int | None = None,
    args_cap: int | None = None,
    start: datetime | None = None,
) -> list[dict[str, Any]]:
    label = f"{placed.agent}:{placed.step.step_id}"
    lines: list[dict[str, Any]] = []
    text = message_text(placed.step.message)
    if message and text.strip():
        lines.append({"turn": turn, "step": label, "source": placed.step.source, "message": text})
    if placed.step.reasoning_content:
        lines.append({"turn": turn, "step": label, "reasoning": placed.step.reasoning_content})
    at = _step_at(placed.step, start)
    for call in tool_call_views([placed]):
        args = _args(call.args, args_cap)
        line: dict[str, Any] = {"turn": turn, "step": label, "tool": call.name, "args": args}
        line["result"] = None if call.result_text is None else cut(call.result_text, result_cap)
        if call.is_error:
            line["error"] = True
        lines.append(line)
    return [{**line, **at} for line in lines]


def turn_lines(
    turn: Turn,
    *,
    include_subagents: bool,
    result_cap: int | None = None,
    args_cap: int | None = None,
    start: datetime | None = None,
    system_cap: int | None = None,
) -> list[dict[str, Any]]:
    """`start` adds when each line happened; `system_cap` lists what the system told the agent on
    the way, cut to that length."""
    main = [placed for placed in turn.steps if placed.agent == MAIN]
    lines: list[dict[str, Any]] = [{**user_line(turn), **_at(_first_stamp(main), start)}]
    if not turn.steps_recorded:
        lines.append({"turn": turn.index, "note": STEPS_MISSING})
    told = [] if system_cap is None else told_by_system(turn)
    for placed in kept(turn.steps, include_subagents=include_subagents):
        if system_cap is not None and any(placed is one for one in told):
            lines.append(_system_line(turn.index, placed, system_cap, start))
        lines += step_lines(
            turn.index,
            placed,
            message=placed.agent != MAIN,
            result_cap=result_cap,
            args_cap=args_cap,
            start=start,
        )
    return lines + _shown_lines(turn, start)


def told_by_system(turn: Turn) -> list[PlacedStep]:
    """The system messages the agent got during the turn, which is how a subagent's result reaches
    it. One that opens the turn is the agent's own prompt, unless a tool's answer opened it."""
    main = [placed for placed in turn.steps if placed.agent == MAIN]
    own = (i for i, placed in enumerate(main) if placed.step.source != "system")
    first = next(own, len(main)) if turn.asked_by is None else 0
    return [
        placed
        for placed in main[first:]
        if placed.step.source == "system" and message_text(placed.step.message).strip()
    ]


def _system_line(turn: int, placed: PlacedStep, cap: int, start: datetime | None) -> dict[str, Any]:
    text = cut(message_text(placed.step.message), cap)
    label = {"turn": turn, "step": f"{MAIN}:{placed.step.step_id}", "source": "system"}
    return {**label, "message": text, **_step_at(placed.step, start)}


def _shown_lines(turn: Turn, start: datetime | None) -> list[dict[str, Any]]:
    lines = [{"turn": turn.index, "role": "assistant", "content": text} for text in turn.shown]
    if start is None or len(turn.shown_by) != len(lines):
        return lines
    return [
        {**line, "step": f"{MAIN}:{step.step_id}", **_step_at(step, start)}
        for line, step in zip(lines, turn.shown_by, strict=True)
    ]


def unplaced_lines(
    view: TurnView,
    *,
    include_subagents: bool,
    result_cap: int | None = None,
    args_cap: int | None = None,
    start: datetime | None = None,
) -> list[dict[str, Any]]:
    steps = kept(view.unassigned_steps, include_subagents=include_subagents)
    return [
        line
        for placed in steps
        for line in step_lines(
            None, placed, message=True, result_cap=result_cap, args_cap=args_cap, start=start
        )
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
                "user": turn.user,
                "steps": len(steps),
                "tools": _tool_counts(steps),
                "shown": "\n".join(turn.shown),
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
    return page_text(_pages([_cut_to_fit(line) for line in lines]), page)


def open_history(view: TurnView, *, page: int = 1) -> str:
    if not view.history:
        return "there is no earlier conversation"
    lines = [{"history": True, "role": m.role, "content": m.content} for m in view.history]
    return page_text(_pages(_in_parts(lines)), page)


def turn_pages(
    view: TurnView,
    index: int,
    *,
    include_subagents: bool,
    start: datetime | None = None,
    system_cap: int | None = None,
) -> list[Page] | str:
    """The pages of a turn, or a sentence that says why there are none."""
    if index == UNPLACED_TURN:
        if not view.unassigned_steps:
            return "every step was placed in a turn"
        lines = unplaced_lines(view, include_subagents=include_subagents, start=start)
        return _pages(_in_parts(lines)) if lines else _SUBAGENTS_ONLY
    found = next((turn for turn in view.turns if turn.index == index), None)
    if found is None:
        return f"turn {index} does not exist: the turns are 1 to {len(view.turns)}"
    lines = turn_lines(
        found, include_subagents=include_subagents, start=start, system_cap=system_cap
    )
    return _pages(_in_parts(lines))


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
        "offset": match.start(),
        "snippet": result[start : match.end() + SNIPPET_CHARS],
    }


def _dumped(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _cut_to_fit(line: dict[str, Any]) -> dict[str, Any]:
    if len(_dumped(line)) <= PAGE_CHARS:
        return line
    return {
        key: cut(value if isinstance(value, str) else _dumped(value))
        if isinstance(value, str | dict | list)
        else value
        for key, value in line.items()
    }


def _in_parts(lines: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The lines, with one longer than a page as several that hold its text piece by piece."""
    return [part for line in lines for part in _parts(line)]


def _parts(line: dict[str, Any]) -> list[dict[str, Any]]:
    if len(_dumped(line)) <= PAGE_CHARS:
        return [line]
    long = {
        key: value if isinstance(value, str) else _dumped(value)
        for key, value in line.items()
        if isinstance(value, str | dict | list) and len(_dumped(value)) > LABEL_CHARS
    }
    pieces = [
        {key: text[i : i + RESULT_CAP_CHARS]}
        for key, text in long.items()
        for i in range(0, len(text), RESULT_CAP_CHARS)
    ]
    if not pieces:
        return [line]
    label = {key: value for key, value in line.items() if key not in long}
    return [
        {**label, "part": i, "parts": len(pieces), **piece} for i, piece in enumerate(pieces, 1)
    ]


def _pages(lines: Iterable[dict[str, Any]]) -> list[Page]:
    pages: list[Page] = [[]]
    size = 0
    for line in lines:
        length = len(_dumped(line))
        if pages[-1] and size + length > PAGE_CHARS:
            pages.append([])
            size = 0
        pages[-1].append(line)
        size += length + 1
    return pages


def page_text(pages: Sequence[Page], page: int) -> str:
    if not 1 <= page <= len(pages):
        return f"page {page} does not exist: there are {len(pages)} pages"
    return "\n".join(map(_dumped, [{"page": page, "pages": len(pages)}, *pages[page - 1]]))
