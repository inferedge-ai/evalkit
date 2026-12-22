from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MAX_TURNS = 50

UserMode = Literal["scripted", "golden", "simulated", "hybrid"]
SIMULATED_MODES: tuple[UserMode, ...] = ("simulated", "hybrid")
SCENARIO_FIELDS = ("persona", "goal", "known", "unknown", "constraints", "difficulty")

Text = Annotated[str, Field(min_length=1)]
ScenarioText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
KnownKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")]


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: Text


class UserSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: UserMode = Field(
        description="Who plays the user. scripted: evalkit sends input.question, then each "
        "of `turns`. golden: the agent answers input.question once, after the fixed `history`. "
        "simulated: after input.question, an LLM plays the user from the scenario fields. "
        "hybrid: evalkit sends input.question and `turns`, then the LLM takes over."
    )
    turns: list[Text] = Field(
        default_factory=list,
        description="Scripted and hybrid modes: the user's messages after input.question, "
        "in order.",
    )
    persona: ScenarioText | None = Field(
        default=None, description="Simulated and hybrid modes: who the user is and how they talk."
    )
    goal: ScenarioText | None = Field(
        default=None,
        description="Simulated and hybrid modes: what the user wants from the conversation. "
        "Required in those modes; the user never pastes it verbatim.",
    )
    known: dict[KnownKey, ScenarioText] = Field(
        default_factory=dict,
        description="Simulated and hybrid modes: facts the user can give when asked, keyed by "
        "a snake_case name, at most one new fact per message.",
    )
    unknown: list[ScenarioText] = Field(
        default_factory=list,
        description="Simulated and hybrid modes: things the user does not know and answers "
        '"I don\'t know" to.',
    )
    constraints: list[ScenarioText] = Field(
        default_factory=list,
        description="Simulated and hybrid modes: rules the user holds to throughout.",
    )
    difficulty: Literal["cooperative", "normal", "hard"] = Field(
        default="normal",
        description="Simulated and hybrid modes: how terse the user is and how much they push "
        "back.",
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
        description="The most user messages evalkit sends, input.question included. Required "
        "in simulated and hybrid modes, on the case or in the suite's defaults.max_turns.",
    )
    success_condition: ScenarioText | None = Field(
        default=None,
        description="Simulated and hybrid modes: when the conversation is over from the user's "
        "side.",
    )

    @model_validator(mode="after")
    def _fits_the_mode(self) -> ConversationSpec:
        mode = self.user.mode
        if mode != "golden" and self.history:
            raise ValueError("conversation.history is for golden mode")
        if mode == "golden":
            _check_golden(self)
        elif mode in SIMULATED_MODES:
            _check_simulated(self)
        else:
            _check_no_scenario(self)
        return self


def turn_limit_problem(spec: ConversationSpec) -> str | None:
    """Checked once suite defaults are applied: a simulated user never runs out of script."""
    mode = spec.user.mode
    if mode not in SIMULATED_MODES:
        return None
    if spec.max_turns is None:
        return f"{mode} mode needs max_turns, on the case or in the suite's defaults.max_turns"
    scripted = 1 + len(spec.user.turns)
    if mode == "hybrid" and spec.max_turns <= scripted:
        return (
            f"hybrid max_turns {spec.max_turns} leaves no turn for the simulated user: "
            f"input.question and conversation.user.turns already send {scripted}"
        )
    return None


def _scenario_fields_set(user: UserSpec) -> list[str]:
    return [name for name in SCENARIO_FIELDS if name in user.model_fields_set]


def _check_no_scenario(spec: ConversationSpec) -> None:
    mode = spec.user.mode
    fields = _scenario_fields_set(spec.user)
    if fields:
        listed = ", ".join(f"conversation.user.{name}" for name in fields)
        raise ValueError(f"{listed}: for simulated and hybrid modes, not {mode}")
    if spec.success_condition is not None:
        raise ValueError(
            f"conversation.success_condition is for simulated and hybrid modes, not {mode}"
        )


def _check_simulated(spec: ConversationSpec) -> None:
    mode = spec.user.mode
    if spec.user.goal is None:
        raise ValueError(f"{mode} mode needs conversation.user.goal: what the user wants")
    if mode == "simulated" and spec.user.turns:
        raise ValueError(
            "simulated mode takes no conversation.user.turns; use hybrid mode to script the "
            "first messages"
        )
    if mode == "hybrid" and not spec.user.turns:
        raise ValueError(
            "hybrid mode needs conversation.user.turns: the scripted messages before the "
            "simulated user takes over"
        )
    if spec.max_turns is not None and (problem := turn_limit_problem(spec)):
        raise ValueError(problem)


def _check_golden(spec: ConversationSpec) -> None:
    _check_no_scenario(spec)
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
