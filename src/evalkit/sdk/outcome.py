from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from evalkit.core.conversation.trajectory_merge import TurnMark


class Outcome(BaseModel):
    run_id: str
    started: datetime
    answer: str | None = None
    output: dict[str, Any] | None = None
    model: str | None = None
    error: str | None = None
    invalid_reason: str | None = None
    status: str = "failed"
    session_id: str | None = None
    trajectory: dict[str, Any] | None = None
    trajectory_note: str | None = None
    trajectory_lacks_turns: bool = False
    wall_ms: int = 0
    ended: bool = False
    span_id: str | None = None
    conversation: dict[str, Any] | None = None
    turn_marks: list[TurnMark] = []

    @property
    def reads_session(self) -> bool:
        """Whether the session's spans are read: always, unless every turn pushed a trajectory."""
        return self.session_id is not None and (
            self.trajectory is None or self.trajectory_lacks_turns
        )
