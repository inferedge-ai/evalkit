from __future__ import annotations

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from evalkit.contracts.enums import RunStatus
from evalkit.contracts.harness import (
    InputAnswer,
    InputQuestion,
    PendingInput,
    QuestionAnswer,
    answer_text,
)


class Message(BaseModel):
    """One message of a running conversation. An agent's reply may be empty.

    `in_run` marks a question the agent paused to ask, and its answer: neither is a turn. It is
    never dumped, because SDK tasks receive the dumped messages.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["user", "assistant"]
    content: str
    in_run: bool = Field(default=False, exclude=True)


class Exchange(BaseModel):
    model_config = ConfigDict(frozen=True)

    pending: PendingInput
    answer: InputAnswer

    def messages(self) -> tuple[Message, Message]:
        questions = self.pending.questions
        asked = [question_text(question) for question in questions]
        if self.pending.message:
            asked.insert(0, self.pending.message)
        said = [said_text(answer) for answer in self.answer.answers]
        if len(questions) > 1:
            said = [f"{q.text} {text}" for q, text in zip(questions, said, strict=True)]
        return (
            Message(role="assistant", content="\n\n".join(asked), in_run=True),
            Message(role="user", content="\n".join(said), in_run=True),
        )


def question_text(question: InputQuestion) -> str:
    choices = [
        f"- {option.label}: {option.description}" if option.description else f"- {option.label}"
        for option in question.options
    ]
    return "\n".join([question.text, *choices])


def said_text(answer: QuestionAnswer) -> str:
    return ", ".join([*answer.selected, *([answer.text] if answer.text else [])])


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
    exchanges: tuple[Exchange, ...] = ()
    invalid_reason: str | None = None


def reply_text(answer: str | None, output: dict | None) -> str | None:
    return None if answer is None and output is None else answer_text(answer, output)


class Transport(Protocol):
    async def send_turn(self, request: TurnRequest) -> TurnReply: ...
