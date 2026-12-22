from __future__ import annotations

from collections.abc import Callable

from evalkit.contracts.conversation import SIMULATED_MODES, ConversationSpec
from evalkit.core.conversation.players import GoldenPlayer, ScriptedPlayer, UserPlayer
from evalkit.core.conversation.simulated import SimulatedPlayer, SimulatorSetup


def player_for(
    spec: ConversationSpec,
    case_input: dict,
    simulator: SimulatorSetup | None = None,
    *,
    session_id: Callable[[], str | None] = lambda: None,
) -> UserPlayer:
    question = case_input.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("a conversation case needs input.question: the user's first message")
    if spec.user.mode == "golden":
        return GoldenPlayer(question)
    if spec.user.mode == "scripted":
        return ScriptedPlayer(question, spec.user.turns)
    if spec.user.mode not in SIMULATED_MODES:
        raise ValueError(f"no user player for mode '{spec.user.mode}'")
    if simulator is None:
        raise ValueError(f"a {spec.user.mode} conversation case needs a judge to play the user")
    return SimulatedPlayer(
        spec,
        question,
        judge=simulator.judge,
        api_key=simulator.api_key,
        settings=simulator.settings,
        session_id=session_id,
    )
