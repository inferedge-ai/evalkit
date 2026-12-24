from __future__ import annotations

from datetime import timedelta

from evalkit.contracts.atif import validate_trajectory
from evalkit.core.conversation.record import MAX_MESSAGE_CHARS, ConversationRecord
from evalkit.core.conversation.trajectory_merge import TurnMark
from evalkit.core.conversation.transport import reply_text
from evalkit.core.trajectory import TrajectoryView, message_text
from evalkit.core.turn_view import Turn, build_turn_view
from evalkit.store.base import AgentRunRecord


def _sent(turn: Turn) -> str:
    """The user's message in full: the record cuts a long one, the stored trajectory does not."""
    if len(turn.user) < MAX_MESSAGE_CHARS:
        return turn.user
    said = (message_text(p.step.message) for p in turn.steps if p.step.source == "user")
    return next((text for text in said if text.startswith(turn.user)), turn.user)


def stored_marks(
    conversation: dict, stored: dict | None, run: AgentRunRecord
) -> list[TurnMark] | None:
    """The turns of a finished run, to split a trajectory fetched again. None when the run did
    not record the time of every turn."""
    record = ConversationRecord.model_validate(conversation)
    if record.turn_started_at is None or record.turn_wall_ms is None:
        return None
    view = build_turn_view(
        record, None if stored is None else TrajectoryView(validate_trajectory(stored))
    )
    assert view is not None
    replies = [turn.shown[-1] if turn.shown else None for turn in view.turns]
    last = reply_text(run.answer, run.output)
    return [
        TurnMark(
            started=started,
            user=user,
            answer=reply,
            finished=started + timedelta(milliseconds=wall_ms + 1),
        )
        for started, wall_ms, user, reply in zip(
            record.turn_started_at,
            record.turn_wall_ms,
            [_sent(turn) for turn in view.turns],
            [*replies[:-1], last or replies[-1]],
            strict=True,
        )
    ]
