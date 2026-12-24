from __future__ import annotations

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from evalkit.contracts.enums import RunStatus
from evalkit.contracts.harness import answer_text


class Message(BaseModel):
    """One message of a running conversation. An agent's reply may be empty."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["user", "assistant"]
    content: str


class TurnRequest(BaseModel):
    """One user turn. The new user message is the last entry of `messages`.

    There is no case input here: each transport is built with it and sends it on every turn.
    """

    model_config = ConfigDict(frozen=True)

    turn: int
    messages: tuple[Message, ...]


class TurnReply(BaseModel):
    model_config = ConfigDict(frozen=True)

    answer: str | None = None
    output: dict | None = None
    error: str | None = None
    status: RunStatus
    model: str | None = None
    ended: bool = False
    run_id: str | None = None
    session_id: str | None = None
    wall_ms: int = 0


def reply_text(answer: str | None, output: dict | None) -> str | None:
    return None if answer is None and output is None else answer_text(answer, output)


class Transport(Protocol):
    async def send_turn(self, request: TurnRequest) -> TurnReply: ...
