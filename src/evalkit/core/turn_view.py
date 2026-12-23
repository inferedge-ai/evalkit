from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal, TypeGuard

from evalkit.contracts.atif import ObservationResult, Step, Trajectory
from evalkit.contracts.harness import Provides
from evalkit.core.conversation.record import MAX_MESSAGE_CHARS, ConversationRecord
from evalkit.core.conversation.trajectory_merge import MISSING_TURNS, parse_stamp, subagent_name
from evalkit.core.conversation.transport import Message
from evalkit.core.trajectory import TrajectoryView, message_text, result_text, turn_groups

MAIN = "main"

Alignment = Literal["stored", "user_steps", "unknown", "no_trajectory"]


@dataclass(frozen=True)
class UserFacingTools:
    user_input: frozenset[str] = frozenset()
    shown_content: frozenset[str] = frozenset()

    @classmethod
    def declared(cls, provides: Provides) -> UserFacingTools:
        return cls(frozenset(provides.user_input_tools), frozenset(provides.shown_content_tools))

    def __bool__(self) -> bool:
        return bool(self.user_input or self.shown_content)


NO_USER_FACING_TOOLS = UserFacingTools()


@dataclass(frozen=True)
class ToolCallView:
    name: str
    args: dict[str, Any]
    result_text: str | None
    is_error: bool
    step_id: int
    agent: str


@dataclass(frozen=True)
class PlacedStep:
    agent: str
    step: Step


@dataclass(frozen=True)
class Turn:
    index: int
    user: str
    shown: tuple[str, ...]
    tool_calls: tuple[ToolCallView, ...]
    steps: tuple[PlacedStep, ...]
    started_at: datetime | None = None
    wall_ms: int | None = None
    asked_by: str | None = None
    steps_recorded: bool = True


@dataclass(frozen=True)
class TurnView:
    turns: tuple[Turn, ...]
    history: tuple[Message, ...]
    alignment: Alignment
    unassigned_steps: tuple[PlacedStep, ...]
    truncated: bool = False

    def render(self, *, include_history: bool = True, tools: bool = False) -> str:
        history = [
            json.dumps({"history": True, "role": m.role, "content": m.content}, ensure_ascii=False)
            for m in (self.history if include_history else ())
        ]
        rendered = render_turns(self.turns, tools=tools)
        return "\n".join([*history, rendered] if rendered else history)

    @property
    def steps_recorded(self) -> bool:
        return self.alignment != "no_trajectory" and all(t.steps_recorded for t in self.turns)

    def cut_turns(self) -> frozenset[int]:
        if not self.truncated:
            return frozenset()
        return frozenset(
            turn.index
            for turn in self.turns
            if any(len(text) >= MAX_MESSAGE_CHARS for text in turn.shown)
        )


def user_line(turn: Turn) -> dict[str, Any]:
    line: dict[str, Any] = {"turn": turn.index, "role": "user", "content": turn.user}
    return line if turn.asked_by is None else {**line, "via": turn.asked_by}


def render_turns(turns: Sequence[Turn], *, tools: bool = False) -> str:
    lines: list[dict[str, Any]] = []
    for turn in turns:
        lines.append(user_line(turn))
        if tools and turn.tool_calls:
            lines.append({"turn": turn.index, "tools": [call.name for call in turn.tool_calls]})
        lines += [{"turn": turn.index, "role": "assistant", "content": text} for text in turn.shown]
    return "\n".join(json.dumps(line, ensure_ascii=False) for line in lines)


def build_turn_view(
    record: ConversationRecord | None,
    view: TrajectoryView | None,
    tools: UserFacingTools = NO_USER_FACING_TOOLS,
) -> TurnView | None:
    trajectory = view.trajectory if view is not None else None
    if record is not None:
        built = _from_record(record, trajectory)
    elif trajectory is not None:
        built = _from_trajectory(trajectory)
    else:
        return None
    if not tools:
        return built
    turns = [part for turn in built.turns for part in _split_turn(turn, tools)]
    numbered = tuple(replace(turn, index=i) for i, turn in enumerate(turns, 1))
    return replace(built, turns=numbered)


@dataclass(frozen=True)
class _Split:
    groups: list[list[Step]]
    alignment: Alignment
    unplaced: list[Step]


def _from_record(record: ConversationRecord, trajectory: Trajectory | None) -> TurnView:
    users, replies = _record_turns(record)
    split = _split_main(trajectory, len(users))
    starts = _starts(record, split.groups, len(users))
    placed: dict[int, list[PlacedStep]] = {}
    if split.alignment == "unknown":
        sub_unplaced = _subagent_steps(trajectory)
    else:
        placed, sub_unplaced = _place_subagents(trajectory, starts)
    missing = _int_set((trajectory.extra or {}).get(MISSING_TURNS)) if trajectory else set()
    turns = []
    for i, (user, reply) in enumerate(zip(users, replies, strict=True)):
        main = split.groups[i] if split.groups else []
        steps = [PlacedStep(MAIN, s) for s in main] + placed.get(i, [])
        turns.append(
            Turn(
                index=i + 1,
                user=user,
                shown=_shown(main, reply),
                tool_calls=tool_call_views(steps),
                steps=tuple(steps),
                started_at=starts[i],
                wall_ms=_at(record.turn_wall_ms, i, len(users)),
                steps_recorded=i + 1 not in missing,
            )
        )
    return TurnView(
        turns=tuple(turns),
        history=tuple(record.messages[: record.history_len]),
        alignment=split.alignment,
        unassigned_steps=tuple([PlacedStep(MAIN, s) for s in split.unplaced] + sub_unplaced),
        truncated=record.truncated,
    )


def _from_trajectory(trajectory: Trajectory) -> TurnView:
    kept, left_out = _marked(trajectory)
    split = _split_on_user_steps(kept)
    starts = [_first_stamp(group) for group in split.groups]
    placed, sub_unplaced = _place_subagents(trajectory, starts)
    turns = []
    for i, group in enumerate(split.groups):
        steps = [PlacedStep(MAIN, s) for s in group] + placed.get(i, [])
        turns.append(
            Turn(
                index=i + 1,
                user=message_text(group[0].message),
                shown=_shown(group, []),
                tool_calls=tool_call_views(steps),
                steps=tuple(steps),
                started_at=starts[i],
            )
        )
    return TurnView(
        turns=tuple(turns),
        history=(),
        alignment="user_steps",
        unassigned_steps=tuple(
            [PlacedStep(MAIN, s) for s in split.unplaced + left_out] + sub_unplaced
        ),
    )


def _record_turns(record: ConversationRecord) -> tuple[list[str], list[list[str]]]:
    users: list[str] = []
    replies: list[list[str]] = []
    for message in record.messages[record.history_len :]:
        if message.role == "user":
            users.append(message.content)
            replies.append([])
        elif message.role == "assistant" and replies:
            replies[-1].append(message.content)
    return users, replies


def _split_main(trajectory: Trajectory | None, count: int) -> _Split:
    if trajectory is None:
        return _Split([], "no_trajectory", [])
    kept, left_out = _marked(trajectory)
    split = _split_stored(kept, (trajectory.extra or {}).get("conversation_turns"), count)
    if split is None:
        split = _split_on_user_steps(kept)
    if len(split.groups) != count:
        everything = [s for s in trajectory.steps if s.source != "system"]
        return _Split([], "unknown", everything)
    return _Split(split.groups, split.alignment, split.unplaced + left_out)


def _marked(trajectory: Trajectory) -> tuple[list[Step], list[Step]]:
    skipped = _int_set((trajectory.extra or {}).get("conversation_unassigned_step_ids"))
    kept = [s for s in trajectory.steps if s.step_id not in skipped]
    left_out = [s for s in trajectory.steps if s.step_id in skipped and s.source != "system"]
    return kept, left_out


def _split_stored(steps: list[Step], boundaries: Any, count: int) -> _Split | None:
    if not isinstance(boundaries, list) or len(boundaries) != count or count == 0:
        return None
    raw = [b.get("first_step_id") if isinstance(b, dict) else None for b in boundaries]
    firsts = [f for f in raw if _is_int(f)]
    if len(firsts) != count or any(a >= b for a, b in zip(firsts, firsts[1:], strict=False)):
        return None
    groups: list[list[Step]] = [[] for _ in firsts]
    unplaced: list[Step] = []
    for step in steps:
        owner = max((i for i, first in enumerate(firsts) if first <= step.step_id), default=None)
        if owner is None:
            if step.source != "system":
                unplaced.append(step)
        else:
            groups[owner].append(step)
    return _Split(groups, "stored", unplaced)


def _split_on_user_steps(steps: Sequence[Step]) -> _Split:
    groups = turn_groups(list(steps))
    turns = [g for g in groups if g[0].source == "user"]
    before = [s for g in groups if g[0].source != "user" for s in g if s.source != "system"]
    return _Split(turns, "user_steps", before)


def _starts(
    record: ConversationRecord, groups: list[list[Step]], count: int
) -> list[datetime | None]:
    recorded = [_aware(t) for t in record.turn_started_at or []]
    if len(recorded) == count and recorded == sorted(recorded):
        return list(recorded)
    if groups:
        return [_first_stamp(group) for group in groups]
    return [None] * count


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _int_set(value: Any) -> set[int]:
    return {v for v in value if _is_int(v)} if isinstance(value, list) else set()


def _subagent_steps(trajectory: Trajectory | None) -> list[PlacedStep]:
    if trajectory is None:
        return []
    return [
        PlacedStep(subagent_name(sub, i), step)
        for i, sub in enumerate(trajectory.subagent_trajectories or [])
        for step in sub.steps
    ]


def _first_stamp(steps: Sequence[Step]) -> datetime | None:
    return next((t for t in (parse_stamp(s.timestamp) for s in steps) if t is not None), None)


def _at(values: list[int] | None, i: int, count: int) -> int | None:
    return values[i] if values is not None and len(values) == count else None


def _place_subagents(
    trajectory: Trajectory | None, starts: Sequence[datetime | None]
) -> tuple[dict[int, list[PlacedStep]], list[PlacedStep]]:
    placed: dict[int, list[PlacedStep]] = {}
    unplaced: list[PlacedStep] = []
    if trajectory is None:
        return placed, unplaced
    pinned = (trajectory.extra or {}).get("conversation_subagent_turns")
    pinned = pinned if isinstance(pinned, dict) else {}
    for i, sub in enumerate(trajectory.subagent_trajectories or []):
        name = subagent_name(sub, i)
        turn = pinned.get(name)
        for step in sub.steps:
            owner = turn - 1 if _is_int(turn) else _owner(step, starts)
            if owner is None or not 0 <= owner < len(starts):
                unplaced.append(PlacedStep(name, step))
            else:
                placed.setdefault(owner, []).append(PlacedStep(name, step))
    return placed, unplaced


def _owner(step: Step, starts: Sequence[datetime | None]) -> int | None:
    stamp = parse_stamp(step.timestamp)
    if stamp is None:
        return None
    return max(
        (i for i, start in enumerate(starts) if start is not None and start <= stamp),
        default=None,
    )


def _normal(text: str) -> str:
    return " ".join(text.split())


def _shown(steps: Sequence[Step], recorded: Sequence[str]) -> tuple[str, ...]:
    texts = [
        text for s in steps if s.source == "agent" and (text := message_text(s.message)).strip()
    ]
    normals = [_normal(text) for text in texts]
    missing = [reply for reply in recorded if _normal(reply) and not _present(reply, normals)]
    return tuple(texts + missing)


def _present(reply: str, normals: Sequence[str]) -> bool:
    wanted = _normal(reply)
    joined = " ".join(normals)
    starts: list[int] = []
    ends: set[int] = set()
    at = 0
    for text in normals:
        starts.append(at)
        ends.add(at + len(text))
        at += len(text) + 1
    was_cut = len(reply) >= MAX_MESSAGE_CHARS
    return any(
        joined.startswith(wanted, start) and (was_cut or start + len(wanted) in ends)
        for start in starts
    )


def trajectory_tool_calls(trajectory: Trajectory) -> tuple[ToolCallView, ...]:
    main = [PlacedStep(MAIN, step) for step in trajectory.steps]
    return tool_call_views(main + _subagent_steps(trajectory))


def tool_call_views(steps: Sequence[PlacedStep]) -> tuple[ToolCallView, ...]:
    calls: list[ToolCallView] = []
    for placed in steps:
        step = placed.step
        results: dict[str, ObservationResult] = {}
        if step.observation is not None:
            results = {r.source_call_id: r for r in step.observation.results if r.source_call_id}
        for call in step.tool_calls or []:
            found = results.get(call.tool_call_id)
            calls.append(
                ToolCallView(
                    name=call.function_name,
                    args=call.arguments,
                    result_text=result_text(found) if found is not None else None,
                    is_error=found is not None and (found.extra or {}).get("is_error") is True,
                    step_id=step.step_id,
                    agent=placed.agent,
                )
            )
    return tuple(calls)


@dataclass
class _Part:
    user: str
    asked_by: str | None
    asked_at: datetime | None = None
    main: list[Step] = field(default_factory=list)
    shown: list[str] = field(default_factory=list)


def _split_turn(turn: Turn, tools: UserFacingTools) -> list[Turn]:
    main = [placed.step for placed in turn.steps if placed.agent == MAIN]
    declared = tools.user_input | tools.shown_content
    if not any(c.function_name in declared for s in main for c in s.tool_calls or []):
        return [turn]
    parts = [_Part(turn.user, turn.asked_by)]
    for step in main:
        parts += _walk(step, parts[-1], tools)
    told = sum(1 for step in main if _agent_text(step))
    parts[-1].shown += turn.shown[told:]
    others = [placed for placed in turn.steps if placed.agent != MAIN]
    starts = [turn.started_at, *(_first_stamp(part.main) or part.asked_at for part in parts[1:])]
    owners = [_owner(placed.step, starts) or 0 for placed in others]
    return [
        Turn(
            index=turn.index,
            user=part.user,
            shown=tuple(part.shown),
            tool_calls=tool_call_views(steps := _part_steps(part, others, owners, i)),
            steps=steps,
            started_at=starts[i],
            wall_ms=turn.wall_ms if len(parts) == 1 else None,
            asked_by=part.asked_by,
            steps_recorded=turn.steps_recorded,
        )
        for i, part in enumerate(parts)
    ]


def _walk(step: Step, part: _Part, tools: UserFacingTools) -> list[_Part]:
    part.main.append(step)
    said = _agent_text(step)
    if said:
        part.shown.append(said)
    results = _results(step)
    added: list[_Part] = []
    for call in step.tool_calls or []:
        if call.function_name not in tools.user_input | tools.shown_content:
            continue
        text = _arguments_text(call.arguments)
        if text.strip() and _normal(text) != _normal(said):
            part.shown.append(text)
        found = results.get(call.tool_call_id)
        answer = result_text(found) if found is not None else ""
        if call.function_name in tools.user_input and answer.strip() and not _failed(found):
            added.append(_Part(answer, call.function_name, parse_stamp(step.timestamp)))
    return added


def _part_steps(
    part: _Part, others: list[PlacedStep], owners: list[int], i: int
) -> tuple[PlacedStep, ...]:
    mine = [placed for placed, owner in zip(others, owners, strict=True) if owner == i]
    return tuple([PlacedStep(MAIN, step) for step in part.main] + mine)


def _agent_text(step: Step) -> str:
    if step.source != "agent":
        return ""
    text = message_text(step.message)
    return text if text.strip() else ""


def _results(step: Step) -> dict[str, ObservationResult]:
    if step.observation is None:
        return {}
    return {r.source_call_id: r for r in step.observation.results if r.source_call_id}


def _failed(found: ObservationResult | None) -> bool:
    return found is not None and (found.extra or {}).get("is_error") is True


def _arguments_text(arguments: dict[str, Any]) -> str:
    values = list(arguments.values())
    if not values:
        return ""
    if len(values) == 1 and isinstance(values[0], str):
        return values[0]
    return json.dumps(arguments, ensure_ascii=False)
