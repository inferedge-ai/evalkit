from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from evalkit.contracts.conversation import ConversationSpec
from evalkit.contracts.enums import RunStatus
from evalkit.contracts.harness import answer_text
from evalkit.core.conversation.players import PlayerFailed, UserPlayer
from evalkit.core.conversation.record import ConversationState, EndedBy, turn_limit
from evalkit.core.conversation.stop_judge import StopCheck, StopJudgeFailed
from evalkit.core.conversation.transport import Message, Transport, TurnReply, TurnRequest

_TURN_FAILURES = {RunStatus.FAILED, RunStatus.TIMEOUT}


class ConversationOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    messages: tuple[Message, ...]
    turn_replies: tuple[TurnReply, ...]
    ended_by: EndedBy
    status: RunStatus
    answer: str | None = None
    output: dict | None = None
    error: str | None = None
    invalid_reason: str | None = None
    reason: str | None = None
    wall_ms: int


class _End(BaseModel):
    ended_by: EndedBy
    status: RunStatus = RunStatus.COMPLETED
    error: str | None = None
    invalid_reason: str | None = None
    reason: str | None = None


async def drive_conversation(
    transport: Transport,
    player: UserPlayer,
    spec: ConversationSpec,
    *,
    state: ConversationState,
    conversation_timeout_s: float | None,
    stop_check: StopCheck | None = None,
) -> ConversationOutcome:
    """Every message, reply and run id lands in `state` as it happens, so a caller whose task
    is cancelled still has the partial conversation. CancelledError is never caught here.
    """
    if state.messages or state.replies or state.run_ids or state.started_at:
        raise ValueError("drive_conversation needs an empty ConversationState")
    started = time.monotonic()
    state.messages.extend(Message(role=t.role, content=t.content) for t in spec.history)
    scope = asyncio.timeout(conversation_timeout_s)
    try:
        async with scope:
            end = await _turns(
                transport, player, state, limit=turn_limit(spec), stop_check=stop_check
            )
    except TimeoutError:
        if not scope.expired():
            raise
        end = _End(
            ended_by="timeout",
            status=RunStatus.TIMEOUT,
            error=f"conversation timed out after {conversation_timeout_s:g}s",
        )
    last = state.replies[-1] if state.replies else None
    return ConversationOutcome(
        messages=tuple(state.messages),
        turn_replies=tuple(state.replies),
        ended_by=end.ended_by,
        status=end.status,
        answer=last.answer if last else None,
        output=last.output if last else None,
        error=end.error,
        invalid_reason=end.invalid_reason,
        reason=end.reason,
        wall_ms=int((time.monotonic() - started) * 1000),
    )


async def _turns(
    transport: Transport,
    player: UserPlayer,
    state: ConversationState,
    *,
    limit: int,
    stop_check: StopCheck | None,
) -> _End:
    turn = 0
    while True:
        if turn == limit:
            return _End(ended_by="max_turns")
        try:
            user = await player.next(tuple(state.messages))
        except PlayerFailed as exc:
            return _End(
                ended_by="simulator_error",
                status=RunStatus.CANCELLED,
                invalid_reason=f"simulated user failed: {exc}",
            )
        if user is None:
            return _End(ended_by="script_end")
        if user.stop is not None and not user.content:
            return _End(ended_by=user.stop)
        turn += 1
        state.messages.append(Message(role="user", content=user.content))
        state.started_at.append(datetime.now(UTC))
        reply = await transport.send_turn(TurnRequest(turn=turn, messages=tuple(state.messages)))
        state.replies.append(reply)
        state.run_ids.append(reply.run_id)
        for exchange in reply.exchanges:
            state.messages.extend(exchange.messages())
        if reply.invalid_reason is not None:
            return _End(
                ended_by="simulator_error",
                status=RunStatus.CANCELLED,
                invalid_reason=reply.invalid_reason,
            )
        answered = reply.answer is not None or reply.output is not None
        if answered:
            text = answer_text(reply.answer, reply.output)
            state.messages.append(Message(role="assistant", content=text))
        if reply.status is not RunStatus.COMPLETED or not answered:
            return _failed(turn, reply)
        if reply.ended:
            return _End(ended_by="agent_ended")
        if user.stop is not None:
            return _End(ended_by=user.stop)
        if stop_check is not None and turn < limit:
            end = await _checked(stop_check, turn, state)
            if end is not None:
                return end


async def _checked(stop_check: StopCheck, turn: int, state: ConversationState) -> _End | None:
    try:
        verdict = await stop_check.check(turn, tuple(state.messages))
    except StopJudgeFailed as exc:
        return _End(
            ended_by="stop_judge_error",
            status=RunStatus.CANCELLED,
            invalid_reason=f"stop judge failed: {exc}",
        )
    if verdict is None:
        return None
    return _End(ended_by=verdict.kind, reason=verdict.reason)


def _failed(turn: int, reply: TurnReply) -> _End:
    status = reply.status if reply.status in _TURN_FAILURES else RunStatus.FAILED
    completed = reply.status is RunStatus.COMPLETED
    reason = reply.error or ("no answer" if completed else f"the agent run ended {reply.status}")
    return _End(ended_by="error", status=status, error=f"turn {turn}: {reason}")
