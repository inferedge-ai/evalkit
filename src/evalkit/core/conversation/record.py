from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from evalkit.contracts.conversation import (
    SIMULATED_MODES,
    ConversationSpec,
    UserMode,
    turn_limit_problem,
)
from evalkit.core.conversation.transport import Message, TurnReply

MAX_MESSAGE_CHARS = 20_000

EndedBy = Literal[
    "user_done",
    "script_end",
    "transfer",
    "out_of_scope",
    "max_turns",
    "agent_ended",
    "timeout",
    "error",
    "cancelled",
    "simulator_error",
    "goal_met",
    "agent_stuck",
    "stop_judge_error",
]


class ConversationRecord(BaseModel):
    """What a conversation run stores in `experiment_runs.conversation`.

    The agent's replies are in the run's trajectory and golden history is in the case, so
    neither is here.
    """

    model_config = ConfigDict(extra="forbid")

    turns: int
    max_turns: int
    ended_by: EndedBy
    reason: str | None = None
    mode: UserMode
    turn_run_ids: list[str | None] = []
    turn_started_at: list[datetime] | None = None
    turn_wall_ms: list[int] | None = None
    session_id: str | None = None
    user_messages: list[str]
    simulator: dict | None = None
    stop_judge: dict | None = None
    truncated: bool = False
    notes: list[str] = []


@dataclass
class ConversationState:
    """Owned by the caller, so a cancelled run keeps its partial conversation."""

    messages: list[Message] = field(default_factory=list)
    replies: list[TurnReply] = field(default_factory=list)
    run_ids: list[str | None] = field(default_factory=list)
    started_at: list[datetime] = field(default_factory=list)


def turn_limit(spec: ConversationSpec) -> int:
    if spec.user.mode == "golden":
        return 1
    if spec.user.mode in SIMULATED_MODES:
        if spec.max_turns is None:
            raise ValueError(turn_limit_problem(spec))
        return spec.max_turns
    script = 1 + len(spec.user.turns)
    return min(spec.max_turns or script, script)


def conversation_record(
    spec: ConversationSpec,
    state: ConversationState,
    *,
    ended_by: EndedBy,
    session_id: str | None,
    reason: str | None = None,
    notes: Sequence[str] = (),
    simulator: dict | None = None,
    stop_judge: dict | None = None,
) -> ConversationRecord:
    sent = [m.content for m in state.messages[len(spec.history) :] if m.role == "user"]
    turns = len(sent)
    return ConversationRecord(
        turns=turns,
        max_turns=turn_limit(spec),
        ended_by=ended_by,
        reason=reason,
        mode=spec.user.mode,
        turn_run_ids=list(state.run_ids),
        turn_started_at=list(state.started_at) if len(state.started_at) == turns else None,
        turn_wall_ms=[r.wall_ms for r in state.replies] if len(state.replies) == turns else None,
        session_id=session_id,
        user_messages=[text[:MAX_MESSAGE_CHARS] for text in sent],
        simulator=simulator,
        stop_judge=stop_judge,
        truncated=any(len(text) > MAX_MESSAGE_CHARS for text in sent),
        notes=list(notes),
    )
