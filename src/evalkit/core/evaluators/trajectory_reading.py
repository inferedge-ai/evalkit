from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field

from evalkit.core.evaluators.trajectory_reader import (
    MAX_HITS,
    RESULT_CAP_CHARS,
    UNPLACED_TURN,
    Page,
    clock_start,
    kept,
    list_turns,
    open_history,
    page_text,
    search_results,
    turn_pages,
)
from evalkit.core.judge import SUBMIT_TOOL, JudgeTool
from evalkit.core.turn_view import TurnView

_TURN = re.compile(r"^turns?[ :](?P<start>\d+)(?:-(?P<end>\d+))?$", re.IGNORECASE)
_REF = re.compile(r"^(?P<agent>.+):(?P<start>\d+)(?:-(?P<end>\d+))?$")

TIMES = """\
"at" says when a line happened, in seconds from the start of the conversation,
where that was recorded. What the assistant showed the user is listed at the end
of the turn, but it was written at the step and time given there, often before
later steps. A subagent works on its own: the assistant knows what a subagent did
only once a "result" or a "system" message in the main trajectory tells it."""

READER_LEGEND = f"""\
The trajectory is too long to show in full, so you read it with tools. It is
organised turn by turn: a turn is the user's message, the agent's steps, then
what the assistant showed the user. Below is page 1 of list_turns: one line per
turn with its number, the user's message, what the assistant showed the user,
how many steps it has and which tools it called. It does not show the work:
what a tool was asked and what it returned is only in open_turn. Lines with "history": true are
earlier conversation the agent was given, not its work. Turn 0, when listed,
holds the steps that could not be placed in a turn; open_turn 0 shows them
with "turn": null.

  list_turns    the list of turns; a long list comes in pages.
  open_history  the messages of the earlier conversation in full, when there is
                one; it comes in pages.
  open_turn     every line of one turn: the user's message, "reasoning" lines,
                "message" lines a subagent step, or a step outside the turns,
                sent or received, tool calls with their "args" and "result"
                ("result": null when no result was recorded, "error": true for
                a failed call), then what the assistant showed the user. A
                result or "system" message longer than
                {RESULT_CAP_CHARS} characters is cut there and ends with
                "[cut at {RESULT_CAP_CHARS} characters]". A long turn comes in
                pages; each page starts with a line giving "page" and "pages".
                A line too long for one page comes as several, "part" 1 to
                "parts": each holds the next piece of its long texts, and its
                short fields again. One step can continue on the next page.
  search        finds text in the tool results, case ignored, including the
                part of a result past the cut. Each hit names the turn, the
                step and the tool, "offset" (where the text starts in the full
                result, counting characters from 0) and the text around it. At
                most {MAX_HITS} hits are shown.
  {SUBMIT_TOOL}        your verdicts, once you have read enough to decide every rubric.

"step" names the trajectory and step: "main:4" is step 4 of the root
trajectory, "<subagent>:7" step 7 of a subagent. Every step you cite must be
one of these; verdicts that cite a step the trajectory does not have, or that
leave a rubric out, are sent back to you. Open a turn before you judge the work
in it, an action or its result. Before you say that work was not done, read
every page of the turns where it should have been.

{TIMES}"""


class ListArgs(BaseModel):
    page: int = Field(default=1, description="The page to read, counting from 1.")


class OpenArgs(BaseModel):
    turn: int = Field(description="The turn's number; 0 for the steps outside turns.")
    page: int = Field(default=1, description="The page to read, counting from 1.")


class SearchArgs(BaseModel):
    text: str = Field(description="The text to find, at most 200 characters.")


class Readings:
    """What a judge that reads with tools has been shown."""

    def __init__(self, view: TurnView) -> None:
        placed = [(turn.index, step) for turn in view.turns for step in turn.steps]
        placed += [(UNPLACED_TURN, step) for step in view.unassigned_steps]
        self._turn_of = {(s.agent, s.step.step_id): turn for turn, s in placed}
        self._work_in = sorted({turn for turn, s in placed if s.step.tool_calls})
        # without turns to put them in, the assistant's words are among the unplaced steps
        self._unaligned = view.alignment == "unknown" and bool(view.unassigned_steps)
        self._turns = [turn.index for turn in view.turns]
        self._listed: set[int] = set()
        self._list_pages: set[int] = set()
        self._list_page_count = 1
        self._steps: set[str] = set()
        self._pages: dict[int, set[int]] = {}
        self._page_count: dict[int, int] = {}

    def listed(self, answer: str) -> str:
        header, *lines = _json_lines(answer) or [{}]
        if header:
            self._list_pages.add(header["page"])
            self._list_page_count = header["pages"]
        for line in lines:
            words = [line.get("user"), line.get("shown")]
            if None not in words and not self._unaligned and not any(map(_is_cut, words)):
                self._listed.add(line["turn"])
        return answer

    def opened(self, turn: int, page: int, pages: Sequence[Page]) -> None:
        if not 1 <= page <= len(pages):
            return
        read = self._pages.setdefault(turn, set())
        read.add(page)
        self._page_count[turn] = len(pages)
        shown: set[str] = set()
        left: set[str] = set()
        for number, lines in enumerate(pages, 1):
            (shown if number in read else left).update(_steps_on(lines))
        self._steps |= shown - left

    def found(self, answer: str) -> str:
        self._steps.update(line["step"] for line in _json_lines(answer) if "step" in line)
        return answer

    def unread(self, where: str, *, words: bool, every_page: bool) -> list[str]:
        """What the judge still has to open before it can judge `where`, a list of places that
        exist. `words` is for a rubric about what was said, which the list of turns shows."""
        missing: dict[int, str] = {}
        for ref in [ref.strip() for ref in re.split(r"[,;]", where) if ref.strip()]:
            turns, steps = self._named(ref)
            if steps and steps <= self._steps and not every_page:
                continue
            for turn in turns:
                if words and turn in self._listed:
                    continue
                whole = every_page or words or bool(steps)
                if to_open := self._to_open(turn, every_page=whole):
                    missing[turn] = to_open
        return list(missing.values())

    def unread_work(self) -> list[str]:
        turns = [self._to_open(turn, every_page=False) for turn in self._work_in]
        return [to_open for to_open in turns if to_open]

    def unread_words(self) -> list[str]:
        if self._unaligned:
            to_open = self._to_open(UNPLACED_TURN, every_page=True)
            return [to_open] if to_open else []
        if pages := _left(self._list_page_count, self._list_pages):
            return [f"list_turns {pages}"]
        unlisted = [turn for turn in self._turns if turn not in self._listed]
        turns = [self._to_open(turn, every_page=True) for turn in unlisted]
        return [to_open for to_open in turns if to_open]

    def _named(self, ref: str) -> tuple[list[int], set[str]]:
        match = _TURN.match(ref) or _REF.match(ref)
        assert match is not None
        numbers = range(int(match["start"]), int(match["end"] or match["start"]) + 1)
        if "agent" not in match.groupdict():
            return [*numbers, *([UNPLACED_TURN] if self._unaligned else [])], set()
        steps = [(match["agent"], n) for n in numbers if (match["agent"], n) in self._turn_of]
        return sorted({self._turn_of[step] for step in steps}), {f"{a}:{n}" for a, n in steps}

    def _to_open(self, turn: int, *, every_page: bool) -> str | None:
        if turn not in self._pages:
            return f"open_turn {turn}"
        pages = _left(self._page_count[turn], self._pages[turn])
        return f"open_turn {turn} {pages}" if pages and every_page else None


def _steps_on(lines: Page) -> set[str]:
    # a line with a role is words, which name the step that wrote them but not its calls
    return {line["step"] for line in lines if "step" in line and "role" not in line}


def _left(count: int, read: set[int]) -> str:
    return ", ".join(f"page {page}" for page in range(1, count + 1) if page not in read)


def _json_lines(answer: str) -> list[dict[str, Any]]:
    # a tool that has nothing to show answers with a plain sentence
    return [json.loads(line) for line in answer.split("\n") if line.startswith("{")]


def _is_cut(text: Any) -> bool:
    return isinstance(text, str) and text.endswith(f"[cut at {RESULT_CAP_CHARS} characters]")


def reader_tools(
    view: TurnView, *, include_subagents: bool, readings: Readings | None = None
) -> list[JudgeTool]:
    seen = readings or Readings(view)

    def list_page(args: ListArgs) -> str:
        return seen.listed(list_turns(view, include_subagents=include_subagents, page=args.page))

    def history_page(args: ListArgs) -> str:
        return open_history(view, page=args.page)

    def open_page(args: OpenArgs) -> str:
        pages = turn_pages(
            view,
            args.turn,
            include_subagents=include_subagents,
            start=clock_start(view),
            system_cap=RESULT_CAP_CHARS,
        )
        if isinstance(pages, str):
            return pages
        seen.opened(args.turn, args.page, pages)
        return page_text(pages, args.page)

    def search(args: SearchArgs) -> str:
        return seen.found(search_results(view, args.text, include_subagents=include_subagents))

    return [
        JudgeTool("list_turns", "List the turns, one line each.", ListArgs, list_page),
        JudgeTool("open_history", "Read the earlier conversation.", ListArgs, history_page),
        JudgeTool("open_turn", "Read every line of one turn.", OpenArgs, open_page),
        JudgeTool("search", "Find text in the tool results, past the cut.", SearchArgs, search),
    ]


def step_ids(view: TurnView, *, include_subagents: bool) -> frozenset[str]:
    steps = [*(s for turn in view.turns for s in turn.steps), *view.unassigned_steps]
    return frozenset(
        f"{s.agent}:{s.step.step_id}" for s in kept(steps, include_subagents=include_subagents)
    )


def cited_places(view: TurnView) -> frozenset[str]:
    turns = frozenset(f"turn:{turn.index}" for turn in view.turns)
    return step_ids(view, include_subagents=True) | turns


def evidence_problem(evidence: str, ids: frozenset[str]) -> str | None:
    refs = [ref.strip() for ref in re.split(r"[,;]", evidence) if ref.strip()]
    if not refs:
        return 'it names no place: give a turn such as "turn 3" or a step such as "main:4"'
    for ref in refs:
        in_turns = _TURN.match(ref)
        match = in_turns or _REF.match(ref)
        if match is None:
            return f'"{ref}" is not a place such as "turn 3" or "main:4-5"'
        agent = "turn" if in_turns else match["agent"]
        start = int(match["start"])
        end = int(match["end"] or start)
        if end < start:
            return f'"{ref}" ends before it starts'
        for number in (start, end):
            if f"{agent}:{number}" not in ids:
                return f"{agent}:{number} is not a step of this trajectory"
    return None
