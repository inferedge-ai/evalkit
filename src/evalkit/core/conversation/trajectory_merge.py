from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from pydantic import BaseModel, ConfigDict

from evalkit.contracts.atif import FinalMetrics, ObservationResult, Step, Trajectory
from evalkit.contracts.enums import TrajectoryStatus
from evalkit.core.trajectory import message_text

SCHEMA_VERSION = "ATIF-v1.8"
_SUMMED = (
    "total_prompt_tokens",
    "total_completion_tokens",
    "total_cached_tokens",
    "total_cost_usd",
)
MISSING_TURNS = "conversation_missing_turns"
UNASSIGNED_STEPS = "conversation_unassigned_step_ids"
_TURN_KEYS = (
    "conversation_turns",
    "conversation_subagent_turns",
    UNASSIGNED_STEPS,
    MISSING_TURNS,
)


class TurnMark(BaseModel):
    model_config = ConfigDict(frozen=True)

    started: datetime
    user: str
    answer: str | None = None
    finished: datetime | None = None


class TurnTrajectory(BaseModel):
    model_config = ConfigDict(frozen=True)

    turn: int
    run_id: str | None
    user: str
    answer: str | None
    trajectory: Trajectory | None
    note: str | None = None


def messages_only(trajectory: Trajectory) -> bool:
    """Whether evalkit wrote this trajectory from the messages alone, with no step of the agent."""
    extra = trajectory.extra or {}
    turns = extra.get("conversation_turns") or []
    if extra.get(UNASSIGNED_STEPS):
        return False
    return bool(turns) and len(extra.get(MISSING_TURNS) or []) == len(turns)


def from_messages(marks: Sequence[TurnMark], session_id: str | None) -> Trajectory:
    turns = [
        TurnTrajectory(turn=n, run_id=None, user=mark.user, answer=mark.answer, trajectory=None)
        for n, mark in enumerate(marks, 1)
    ]
    return merge_turns(turns, session_id)[0]


def merge_turns(
    turns: Sequence[TurnTrajectory], session_id: str | None
) -> tuple[Trajectory, TrajectoryStatus, str | None]:
    steps: list[Step] = []
    boundaries: list[dict] = []
    unclashed = _unclashed(turns)
    for turn in unclashed:
        boundaries.append(
            {"turn": turn.turn, "run_id": turn.run_id, "first_step_id": len(steps) + 1}
        )
        steps.extend(_turn_steps(turn))
    renumbered = [step.model_copy(update={"step_id": i}) for i, step in enumerate(steps, 1)]
    present = [turn.trajectory for turn in turns if turn.trajectory is not None]
    missing = [turn for turn in turns if turn.trajectory is None]
    first = present[0] if present else None
    owned = [(turn.turn, sub) for turn in unclashed for sub in _subagents(turn)]
    subagents = [sub for _, sub in owned]
    pins = {subagent_name(sub, i): n for i, (n, sub) in enumerate(owned)}
    extra = {**_without_turn_keys(first.extra if first else None), "conversation_turns": boundaries}
    if missing:
        extra[MISSING_TURNS] = [turn.turn for turn in missing]
    if pins:
        extra["conversation_subagent_turns"] = pins
    merged = Trajectory(
        schema_version=first.schema_version if first else SCHEMA_VERSION,
        session_id=session_id,
        agent=first.agent if first else None,
        steps=renumbered,
        final_metrics=_summed_metrics(present, len(renumbered)) if not missing else None,
        subagent_trajectories=subagents or None,
        extra=extra,
    )
    return merged, *_status(turns, missing)


def _without_turn_keys(extra: dict | None) -> dict:
    return {key: value for key, value in (extra or {}).items() if key not in _TURN_KEYS}


def subagent_name(sub: Trajectory, index: int) -> str:
    return sub.trajectory_id or f"subagent_trajectories[{index}]"


def check_session_trajectory(trajectory: Trajectory, aligned: Trajectory, turns: int) -> str | None:
    """What a session trajectory lacks of its first `turns` turns, once aligned to them."""
    users = sum(1 for step in trajectory.steps if step.source == "user")
    if users < turns:
        return f"the session trajectory holds {users} user messages for {turns} turns"
    missing = [n for n in (aligned.extra or {}).get(MISSING_TURNS) or [] if n <= turns]
    if not missing:
        return None
    names = ", ".join(str(n) for n in missing)
    plural = "turns" if len(missing) > 1 else "turn"
    return f"the session trajectory has no agent step for {plural} {names}"


def _subagents(turn: TurnTrajectory) -> list[Trajectory]:
    if turn.trajectory is None:
        return []
    return list(turn.trajectory.subagent_trajectories or [])


def _unclashed(turns: Sequence[TurnTrajectory]) -> list[TurnTrajectory]:
    seen: set[str] = set()
    result: list[TurnTrajectory] = []
    for turn in turns:
        if turn.trajectory is None:
            result.append(turn)
            continue
        ids = {sub.trajectory_id for sub in _subagents(turn) if sub.trajectory_id}
        taken = seen | ids
        renames: dict[str, str] = {}
        for old in sorted(ids & seen):
            renames[old] = _free_id(f"{old}-turn{turn.turn}", taken)
            taken.add(renames[old])
        seen |= taken
        if renames:
            trajectory = _renamed(turn.trajectory, renames)
            turn = turn.model_copy(update={"trajectory": trajectory})
        result.append(turn)
    return result


def _free_id(wanted: str, taken: set[str]) -> str:
    candidate, n = wanted, 1
    while candidate in taken:
        n += 1
        candidate = f"{wanted}-{n}"
    return candidate


def _rename(value: str | None, renames: dict[str, str]) -> str | None:
    return renames.get(value, value) if value else value


def _renamed(trajectory: Trajectory, renames: dict[str, str]) -> Trajectory:
    subagents = [
        sub.model_copy(update={"trajectory_id": _rename(sub.trajectory_id, renames)})
        for sub in trajectory.subagent_trajectories or []
    ]
    steps = [_renamed_refs(step, renames) for step in trajectory.steps]
    return trajectory.model_copy(update={"steps": steps, "subagent_trajectories": subagents})


def _renamed_refs(step: Step, renames: dict[str, str]) -> Step:
    if step.observation is None:
        return step
    results = [_renamed_result(result, renames) for result in step.observation.results]
    observation = step.observation.model_copy(update={"results": results})
    return step.model_copy(update={"observation": observation})


def _renamed_result(result: ObservationResult, renames: dict[str, str]) -> ObservationResult:
    if not result.subagent_trajectory_ref:
        return result
    refs = [
        ref.model_copy(update={"trajectory_id": _rename(ref.trajectory_id, renames)})
        for ref in result.subagent_trajectory_ref
    ]
    return result.model_copy(update={"subagent_trajectory_ref": refs})


def align_turns(
    trajectory: Trajectory, marks: Sequence[TurnMark], *, covered: int | None = None
) -> Trajectory:
    """For a trajectory that covers a whole session. An agent may add user steps of its own, and
    the span converter drops a user message whose text it has already seen, so turns are found
    from what was said, and a turn missing its message or its reply gets it back here.
    A trajectory recorded after turn `covered` has no step of a later turn."""
    later = marks[covered:] if covered is not None else []
    marks = marks[: len(marks) - len(later)]
    earlier = _earlier_exchange(trajectory.steps, marks)
    own = trajectory.steps[earlier:]
    untimed = all(parse_stamp(step.timestamp) is None for step in own)
    users = _user_positions(own, marks)
    if untimed:
        users = _with_counted(own, marks, users)
    if untimed and len(marks) > 1 and not users and not _reply_positions(own, marks):
        windows: list[list[Step]] = [[] for _ in marks]
        left = [step for step in own if step.source != "system"]
    else:
        windows, left = _windows(own, marks, users, untimed=untimed)
    steps: list[Step] = list(trajectory.steps[:earlier])
    boundaries: list[dict] = []
    missing: list[int] = []
    windows = [*windows, *([] for _ in later)]
    for n, (mark, window) in enumerate(zip([*marks, *later], windows, strict=True), 1):
        boundaries.append({"turn": n, "run_id": None, "first_step_id": len(steps) + 1})
        steps.extend(_with_messages(window, mark.user, mark.answer))
        if all(step.source != "agent" for step in window):
            missing.append(n)
    placed = len(steps)
    renumbered = [
        step.model_copy(update={"step_id": i}) for i, step in enumerate([*steps, *left], 1)
    ]
    extra = {**_without_turn_keys(trajectory.extra), "conversation_turns": boundaries}
    if missing:
        extra[MISSING_TURNS] = missing
    if left:
        extra[UNASSIGNED_STEPS] = list(range(placed + 1, len(renumbered) + 1))
    return trajectory.model_copy(update={"steps": renumbered, "extra": extra})


def _earlier_exchange(steps: Sequence[Step], marks: Sequence[TurnMark]) -> int:
    """How many steps come from before the conversation, such as the case's history."""
    opening = _plain(marks[0].user) if marks else None
    places = [i for i, s in enumerate(steps) if s.source == "user" and _plain(s.message) == opening]
    if not places or len(places) > sum(1 for mark in marks if _plain(mark.user) == opening):
        return 0
    before = {step.source for step in steps[: places[0]]}
    return places[0] if {"user", "agent"} <= before else 0


def _windows(
    steps: Sequence[Step], marks: Sequence[TurnMark], users: dict[int, int], *, untimed: bool
) -> tuple[list[list[Step]], list[Step]]:
    starts = [_to_millisecond(mark.started) for mark in marks]
    bounds = _user_bounds(len(steps), len(marks), users)
    replies = {
        turn: at
        for turn, at in _reply_positions(steps, marks).items()
        if bounds[at][0] <= turn <= bounds[at][1]
    }
    lag = _clock_lag(steps, marks, replies)
    stamps = [stamp + lag if (stamp := parse_stamp(step.timestamp)) else None for step in steps]
    bounds = _bounds_from_replies(stamps, starts, replies, bounds)
    turns = [
        _within(_turn_at(stamp, starts), bound) for stamp, bound in zip(stamps, bounds, strict=True)
    ]
    before = _carried(turns, 0)
    after = _carried(turns[::-1], len(starts) - 1)[::-1]
    windows: list[list[Step]] = [[] for _ in starts]
    left: list[Step] = []
    for step, turn, low, high, bound in zip(steps, turns, before, after, bounds, strict=True):
        low, high = _within(low, bound), _within(high, bound)
        owner = turn if turn is not None else _unstamped_owner(step, low, high, untimed=untimed)
        if owner is None:
            left.append(step)
        else:
            windows[owner].append(step)
    return windows, left


def _turn_at(stamp: datetime | None, starts: Sequence[datetime]) -> int | None:
    if stamp is None:
        return None
    return max((i for i, start in enumerate(starts) if start <= stamp), default=0)


def _carried(turns: Sequence[int | None], default: int) -> list[int]:
    carried: list[int] = []
    current = default
    for turn in turns:
        current = turn if turn is not None else current
        carried.append(current)
    return carried


def _unstamped_owner(step: Step, low: int, high: int, *, untimed: bool) -> int | None:
    if low == high or (step.source != "agent" and not untimed):
        return high
    return None


def _within[T: (int, int | None)](turn: T, bound: tuple[int, int]) -> T:
    return turn if turn is None else min(max(turn, bound[0]), bound[1])


def _user_bounds(steps: int, turns: int, found: dict[int, int]) -> list[tuple[int, int]]:
    """The first and last turn each step can belong to, from the user messages found in order.
    The agent's clock may differ from the SDK's, so timestamps only decide between these."""
    bounds: list[tuple[int, int]] = []
    for k in range(steps):
        low = max((turn for turn, at in found.items() if at <= k), default=0)
        high = min((turn - 1 for turn, at in found.items() if at > k), default=turns - 1)
        bounds.append((low, high))
    return bounds


def _clock_lag(
    steps: Sequence[Step], marks: Sequence[TurnMark], replies: dict[int, int]
) -> timedelta:
    """How far the agent's clock is behind the SDK's. A reply is written before the SDK gets
    it, so the smallest gap between the two is the lag plus the quickest delivery. An agent
    may also be slow to send its replies, so the gap counts only when the timestamps cannot
    be right: a step before the conversation, or a reply outside its own turn."""
    zero = timedelta(0)
    late: list[timedelta] = []
    early: list[timedelta] = []
    for turn, at in replies.items():
        begun, ended = parse_stamp(steps[at].timestamp), _ended(steps[at])
        finished = marks[turn].finished
        if begun is None or ended is None or finished is None:
            continue
        late.append(finished - ended)
        early.append(_to_millisecond(marks[turn].started) - begun)
    if not late:
        return zero
    first = next((stamp for step in steps if (stamp := parse_stamp(step.timestamp))), None)
    before = first is not None and first < _to_millisecond(marks[0].started)
    if min(late) >= zero and max(early) <= zero and not before:
        return zero
    return max(min(late), max(early))


def _ended(step: Step) -> datetime | None:
    extra = (step.model_extra or {}).get("extra")
    ended = extra.get("ended_at") if isinstance(extra, dict) else None
    return parse_stamp(ended) if isinstance(ended, str) else None


def _bounds_from_replies(
    stamps: Sequence[datetime | None],
    starts: Sequence[datetime],
    found: dict[int, int],
    bounds: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """An agent may go on working after its reply, so a reply ends its turn only when the
    timestamps cannot tell: there are none, or some reply is stamped outside its own turn."""
    clock_off = all(stamp is None for stamp in stamps) or any(
        _turn_at(stamps[at], starts) not in (None, turn) for turn, at in found.items()
    )
    narrowed: list[tuple[int, int]] = []
    for k, (low, high) in enumerate(bounds):
        last = min((turn for turn, at in found.items() if at >= k), default=high)
        first = max(
            (turn + 1 if clock_off and at < k else turn for turn, at in found.items() if at <= k),
            default=low,
        )
        high = min(high, last)
        narrowed.append((min(max(low, first), high), high))
    return narrowed


def _reply_positions(steps: Sequence[Step], marks: Sequence[TurnMark]) -> dict[int, int]:
    texts = [_plain(step.message) if step.source == "agent" else None for step in steps]
    wanted = [_plain(mark.answer) for mark in marks]
    found: dict[int, int] = {}
    after = 0
    for turn, reply in enumerate(wanted):
        if not reply or texts.count(reply) != wanted.count(reply):
            continue
        at = next((i for i in range(after, len(texts)) if texts[i] == reply), None)
        if at is not None:
            found[turn] = at
            after = at + 1
    return found


def _user_positions(steps: Sequence[Step], marks: Sequence[TurnMark]) -> dict[int, int]:
    texts = [_plain(step.message) if step.source == "user" else None for step in steps]
    wanted = [_plain(mark.user) for mark in marks]
    after = next((i for i, step in enumerate(steps) if step.source == "agent"), len(steps))
    found: dict[int, int] = {}
    for turn in range(1, len(marks)):
        places = [i for i in range(after, len(steps)) if texts[i] == wanted[turn]]
        if not places or len(places) > wanted[turn:].count(wanted[turn]):
            continue
        found[turn] = places[0]
        after = places[0] + 1
    return found


def _with_counted(
    steps: Sequence[Step], marks: Sequence[TurnMark], found: dict[int, int]
) -> dict[int, int]:
    """An agent may reword the messages it was sent. Between two messages that were found, the
    user steps are the turns still missing when there are as many of them."""
    users = [i for i, step in enumerate(steps) if step.source == "user"]
    known = [(-1, -1), *sorted(found.items()), (len(marks), len(steps))]
    filled = dict(found)
    for (turn, at), (next_turn, next_at) in pairwise(known):
        between = [i for i in users if at < i < next_at]
        if len(between) == next_turn - turn - 1:
            filled.update(zip(range(turn + 1, next_turn), between, strict=True))
    filled.pop(0, None)
    bounds = _user_bounds(len(steps), len(marks), filled)
    replies = _reply_positions(steps, marks)
    if any(not bounds[at][0] <= turn <= bounds[at][1] for turn, at in replies.items()):
        return found
    return filled


def _plain(message: object) -> str | None:
    return " ".join(message.split()) if isinstance(message, str) else None


def _to_millisecond(moment: datetime) -> datetime:
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def parse_stamp(timestamp: str | None) -> datetime | None:
    if timestamp is None:
        return None
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _turn_steps(turn: TurnTrajectory) -> list[Step]:
    own = turn.trajectory.steps if turn.trajectory is not None else []
    return _with_messages(own, turn.user, turn.answer)


def _with_messages(own: Sequence[Step], user: str, answer: str | None) -> list[Step]:
    steps = _with_user(own, user)
    if answer is None or not answer.strip() or _was_said(answer, own):
        return steps
    return [*steps, Step(step_id=0, source="agent", message=answer)]


def _was_said(reply: str, steps: Sequence[Step]) -> bool:
    """An agent may send one reply in several messages, so a run of whole messages counts."""
    texts = [
        " ".join(message_text(step.message).split()) for step in steps if step.source == "agent"
    ]
    said = [text for text in texts if text]
    wanted = f"{' '.join(reply.split())} "
    return any(_joins_to(said[first:], wanted) for first in range(len(said)))


def _joins_to(texts: Sequence[str], wanted: str) -> bool:
    rest = wanted
    for text in texts:
        if not rest.startswith(f"{text} "):
            return False
        rest = rest[len(text) + 1 :]
        if not rest:
            return True
    return False


def _with_user(own: Sequence[Step], text: str) -> list[Step]:
    if any(step.source == "user" and _plain(step.message) == _plain(text) for step in own):
        return list(own)
    user = Step(step_id=0, source="user", message=text)
    first_agent = next((i for i, step in enumerate(own) if step.source == "agent"), len(own))
    return [*own[:first_agent], user, *own[first_agent:]]


def _summed_metrics(present: Sequence[Trajectory], step_count: int) -> FinalMetrics | None:
    metrics = [t.final_metrics for t in present]
    if not metrics or any(m is None for m in metrics):
        return None
    totals: dict[str, float | int | None] = {}
    for name in _SUMMED:
        values = [getattr(m, name) for m in metrics if getattr(m, name) is not None]
        totals[name] = sum(values) if values else None
    return FinalMetrics.model_validate({**totals, "total_steps": step_count})


def _status(
    turns: Sequence[TurnTrajectory], missing: Sequence[TurnTrajectory]
) -> tuple[TrajectoryStatus, str | None]:
    if not missing:
        return TrajectoryStatus.VALID, None
    names = ", ".join(str(turn.turn) for turn in missing)
    plural = "turns" if len(missing) > 1 else "turn"
    note = f"{plural} {names} {'have' if len(missing) > 1 else 'has'} no trajectory"
    if len(missing) == len(turns):
        return TrajectoryStatus.UNAVAILABLE, note
    return TrajectoryStatus.PARTIAL, note
