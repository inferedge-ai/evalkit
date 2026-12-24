from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from evalkit.core.conversation.transport import Message

StopReason = Literal["user_done", "script_end", "transfer", "out_of_scope"]


class PlayerFailed(Exception):
    pass


class UserTurn(BaseModel):
    model_config = ConfigDict(frozen=True)

    content: str
    stop: StopReason | None = None


class UserPlayer(Protocol):
    notes: list[str]

    async def next(self, messages: Sequence[Message]) -> UserTurn | None: ...

    def record(self, cost_map: dict) -> dict: ...


class ScriptedPlayer:
    def __init__(self, question: str, turns: Sequence[str]) -> None:
        self._lines = (question, *turns)
        self._sent = 0
        self.notes: list[str] = []

    async def next(self, messages: Sequence[Message]) -> UserTurn | None:
        if self._sent >= len(self._lines):
            return None
        content = self._lines[self._sent]
        self._sent += 1
        last = self._sent == len(self._lines)
        return UserTurn(content=content, stop="script_end" if last else None)

    def record(self, cost_map: dict) -> dict:
        return {}


class GoldenPlayer(ScriptedPlayer):
    def __init__(self, question: str) -> None:
        super().__init__(question, ())
