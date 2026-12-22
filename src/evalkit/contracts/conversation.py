from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_TURNS = 50

UserMode = Literal["scripted", "golden", "simulated", "hybrid"]
SUPPORTED_MODES: tuple[UserMode, ...] = ("scripted", "golden")

Text = Annotated[str, Field(min_length=1)]


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: Text


class UserSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: UserMode = Field(
        description="Who plays the user. scripted: evalkit sends input.question, then each "
        "of `turns`. golden: the agent answers input.question once, after the fixed `history`. "
        "simulated and hybrid are not accepted yet."
    )
    turns: list[Text] = Field(
        default_factory=list,
        description="Scripted mode: the user's messages after input.question, in order.",
    )


class ConversationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user: UserSpec
    history: list[Turn] = Field(
        default_factory=list,
        description="Golden mode: the fixed conversation before input.question, alternating "
        "user and assistant turns and ending with an assistant turn.",
    )
    max_turns: Annotated[int, Field(ge=1, le=MAX_TURNS)] | None = Field(
        default=None,
        description="The most user messages evalkit sends, input.question included.",
    )

    @model_validator(mode="after")
    def _fits_the_mode(self) -> ConversationSpec:
        mode = self.user.mode
        if mode not in SUPPORTED_MODES:
            raise ValueError(
                f"conversation.user.mode '{mode}' is not supported yet; use scripted or golden"
            )
        if mode == "scripted" and self.history:
            raise ValueError("conversation.history is for golden mode")
        if mode == "golden":
            _check_golden(self)
        return self


def _check_golden(spec: ConversationSpec) -> None:
    if spec.user.turns:
        raise ValueError(
            "golden mode takes no conversation.user.turns; put earlier turns in "
            "conversation.history"
        )
    if spec.max_turns is not None:
        raise ValueError("golden mode generates exactly one reply; leave out max_turns")
    roles = [turn.role for turn in spec.history]
    expected = ["user", "assistant"] * (len(roles) // 2)
    if not roles or roles != expected:
        raise ValueError(
            "golden conversation.history alternates user and assistant turns, starting with "
            "user and ending with assistant"
        )
