from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta

from evalkit.contracts.atif import Trajectory, TrajectoryValidationError, validate_trajectory
from evalkit.contracts.conversation import ConversationSpec
from evalkit.contracts.enums import RunStatus
from evalkit.core.conversation.loop import ConversationOutcome, drive_conversation
from evalkit.core.conversation.record import ConversationState, conversation_record
from evalkit.core.conversation.simulated import SimulatorSetup
from evalkit.core.conversation.stop_judge import stop_judge_for
from evalkit.core.conversation.trajectory_merge import (
    TurnMark,
    TurnTrajectory,
    align_turns,
    check_session_trajectory,
    merge_turns,
)
from evalkit.core.conversation.transport import TurnReply, TurnRequest, reply_text
from evalkit.core.conversation.users import player_for
from evalkit.sdk.outcome import Outcome

TurnCall = Callable[[list[dict[str, str]], int], Awaitable[Outcome]]


class SdkTransport:
    def __init__(self, call: TurnCall) -> None:
        self._call = call
        self.outcomes: list[Outcome] = []

    async def send_turn(self, request: TurnRequest) -> TurnReply:
        messages = [message.model_dump() for message in request.messages]
        outcome = await self._call(messages, request.turn)
        self.outcomes.append(outcome)
        return TurnReply(
            answer=outcome.answer,
            output=outcome.output,
            error=outcome.error,
            status=RunStatus(outcome.status),
            model=outcome.model,
            ended=outcome.ended,
            run_id=outcome.span_id,
            session_id=outcome.session_id,
            wall_ms=outcome.wall_ms,
        )


async def converse(
    call: TurnCall,
    spec: ConversationSpec,
    case_input: dict,
    *,
    session: str,
    started: datetime,
    session_trajectory: bool = False,
    simulator: SimulatorSetup | None = None,
) -> Outcome:
    transport = SdkTransport(call)
    state = ConversationState()
    player = player_for(spec, case_input, simulator, session_id=lambda: session)
    checker = stop_judge_for(spec, simulator, session_id=lambda: session)
    result = await drive_conversation(
        transport,
        player,
        spec,
        state=state,
        conversation_timeout_s=None,
        stop_check=checker,
    )
    turns = transport.outcomes
    costs = simulator.cost_map if simulator else {}
    users = [m.content for m in result.messages if m.role == "user"][len(spec.history) // 2 :]
    marks = [
        TurnMark(
            started=turn.started,
            user=user,
            answer=reply_text(turn.answer, turn.output),
            # wall_ms is rounded down, and a reply cannot arrive before it was written
            finished=turn.started + timedelta(milliseconds=turn.wall_ms + 1),
        )
        for turn, user in zip(turns, users, strict=False)
    ]
    outcome = _combined(
        result,
        turns,
        marks,
        session=session,
        started=started,
        session_trajectory=session_trajectory,
    )
    outcome.turn_marks = marks
    record = conversation_record(
        spec,
        state,
        ended_by=result.ended_by,
        session_id=outcome.session_id,
        reason=result.reason,
        notes=[*player.notes, *(checker.notes if checker else [])],
        simulator=player.record(costs) or None,
        stop_judge=checker.record(costs) if checker else None,
    )
    outcome.conversation = record.model_dump(mode="json")
    return outcome


def _combined(
    result: ConversationOutcome,
    turns: Sequence[Outcome],
    marks: Sequence[TurnMark],
    *,
    session: str,
    started: datetime,
    session_trajectory: bool,
) -> Outcome:
    last_error = turns[-1].error if turns else None
    outcome = Outcome(
        run_id=session,
        started=started,
        answer=result.answer,
        output=result.output,
        model=next((t.model for t in reversed(turns) if t.model), None),
        error=result.error or last_error,
        invalid_reason=result.invalid_reason,
        status=result.status.value,
        wall_ms=result.wall_ms,
    )
    sessions = sorted({t.session_id or session for t in turns})
    if len(sessions) > 1:
        outcome.status = RunStatus.FAILED.value
        outcome.invalid_reason = None
        outcome.error = (
            f"a conversation is one session, but its turns used session ids "
            f"{', '.join(sessions)}; return the same RunResult.session_id on every turn"
        )
        return outcome
    outcome.session_id = sessions[0] if sessions else session
    if session_trajectory:
        outcome.trajectory, outcome.trajectory_note = _aligned(turns, marks)
    elif any(t.trajectory is not None for t in turns):
        outcome.trajectory, outcome.trajectory_note = _merged(result, turns, outcome.session_id)
        outcome.trajectory_lacks_turns = any(t.trajectory is None for t in turns)
    return outcome


def _aligned(turns: Sequence[Outcome], marks: Sequence[TurnMark]) -> tuple[dict | None, str | None]:
    pushes = [(n, turn.trajectory) for n, turn in enumerate(turns, 1) if turn.trajectory]
    if not pushes:
        return None, None
    covered, pushed = pushes[-1]
    try:
        trajectory = validate_trajectory(pushed)
    except TrajectoryValidationError:
        return pushed, None
    completed = sum(1 for turn in turns if turn.status == RunStatus.COMPLETED)
    aligned = align_turns(trajectory, marks, covered=covered)
    note = check_session_trajectory(trajectory, aligned, completed)
    return aligned.model_dump(mode="json", exclude_none=True), note


def _merged(
    result: ConversationOutcome, turns: Sequence[Outcome], session_id: str
) -> tuple[dict, str | None]:
    users = [m.content for m in result.messages if m.role == "user"][-len(turns) :]
    parsed: list[Trajectory | None] = []
    for turn in turns:
        if turn.trajectory is None:
            parsed.append(None)
            continue
        try:
            parsed.append(validate_trajectory(turn.trajectory))
        except TrajectoryValidationError:
            return turn.trajectory, None
    merged, _, note = merge_turns(
        [
            TurnTrajectory(
                turn=n,
                run_id=t.span_id,
                user=user,
                answer=reply_text(t.answer, t.output),
                trajectory=trajectory,
            )
            for n, (t, user, trajectory) in enumerate(zip(turns, users, parsed, strict=True), 1)
        ],
        session_id,
    )
    return merged.model_dump(mode="json", exclude_none=True), note
