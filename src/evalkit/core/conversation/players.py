from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from evalkit.contracts.conversation import ConversationSpec
from evalkit.core.conversation.transport import Message

StopReason = Literal["user_done", "script_end"]


class UserTurn(BaseModel):
    model_config = ConfigDict(frozen=True)

    content: str
    stop: StopReason | None = None


class UserPlayer(Protocol):
    async def next(self, messages: Sequence[Message]) -> UserTurn | None: ...

    def record(self, cost_map: dict) -> dict: ...


class ScriptedPlayer:
    def __init__(self, question: str, turns: Sequence[str]) -> None:
        self._lines = (question, *turns)
        self._sent = 0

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


def player_for(spec: ConversationSpec, case_input: dict) -> UserPlayer:
    question = case_input.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("a conversation case needs input.question: the user's first message")
    if spec.user.mode == "golden":
        return GoldenPlayer(question)
    if spec.user.mode == "scripted":
        return ScriptedPlayer(question, spec.user.turns)
    raise ValueError(f"no user player for mode '{spec.user.mode}'")
