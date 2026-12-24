from __future__ import annotations

import re

from pydantic import BaseModel, Field

from evalkit.core.evaluators.trajectory_reader import (
    MAX_HITS,
    RESULT_CAP_CHARS,
    kept,
    list_turns,
    open_history,
    open_turn,
    search_results,
)
from evalkit.core.judge import SUBMIT_TOOL, JudgeTool
from evalkit.core.turn_view import TurnView

_TURN = re.compile(r"^turns? (?P<start>\d+)(?:-(?P<end>\d+))?$", re.IGNORECASE)
_REF = re.compile(r"^(?P<agent>.+):(?P<start>\d+)(?:-(?P<end>\d+))?$")

READER_LEGEND = f"""\
The trajectory is too long to show in full, so you read it with tools. It is
organised turn by turn: a turn is the user's message, the agent's steps, then
what the assistant showed the user. Below is page 1 of list_turns: one line per
turn with its number, a preview of the user's message and of what was shown,
how many steps it has and which tools it called. Lines with "history": true are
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
                result longer than
                {RESULT_CAP_CHARS} characters is cut there and ends with
                "[cut at {RESULT_CAP_CHARS} characters]". A long turn comes in
                pages; each page starts with a line giving "page" and "pages".
  search        finds text in the tool results, case ignored, including the
                part of a result past the cut. Each hit names the turn, the
                step and the tool, "at" (where the text starts in the full
                result, counting characters from 0) and the text around it. At
                most {MAX_HITS} hits are shown.
  {SUBMIT_TOOL}        your verdicts, once you have read enough to decide every rubric.

"step" names the trajectory and step: "main:4" is step 4 of the root
trajectory, "<subagent>:7" step 7 of a subagent. Every step you cite must be
one of these; verdicts that cite a step the trajectory does not have, or that
leave a rubric out, are sent back to you."""


class ListArgs(BaseModel):
    page: int = Field(default=1, description="The page to read, counting from 1.")


class OpenArgs(BaseModel):
    turn: int = Field(description="The turn's number; 0 for the steps outside turns.")
    page: int = Field(default=1, description="The page to read, counting from 1.")


class SearchArgs(BaseModel):
    text: str = Field(description="The text to find, at most 200 characters.")


def reader_tools(view: TurnView, *, include_subagents: bool) -> list[JudgeTool]:
    def list_page(args: ListArgs) -> str:
        return list_turns(view, include_subagents=include_subagents, page=args.page)

    def history_page(args: ListArgs) -> str:
        return open_history(view, page=args.page)

    def open_page(args: OpenArgs) -> str:
        return open_turn(view, args.turn, include_subagents=include_subagents, page=args.page)

    def search(args: SearchArgs) -> str:
        return search_results(view, args.text, include_subagents=include_subagents)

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
