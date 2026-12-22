import pytest

from evalkit.contracts.conversation import ConversationSpec
from evalkit.core.conversation.players import (
    GoldenPlayer,
    ScriptedPlayer,
    UserTurn,
)
from evalkit.core.conversation.users import player_for


async def drain(player, limit=10):
    seen = []
    for _ in range(limit):
        turn = await player.next([])
        if turn is None:
            break
        seen.append(turn)
    return seen


async def test_scripted_yields_question_then_turns_and_flags_the_last():
    turns = await drain(ScriptedPlayer("hi", ["more", "thanks"]))
    assert turns == [
        UserTurn(content="hi"),
        UserTurn(content="more"),
        UserTurn(content="thanks", stop="script_end"),
    ]


async def test_scripted_without_turns_stops_after_the_question():
    assert await drain(ScriptedPlayer("hi", [])) == [UserTurn(content="hi", stop="script_end")]


async def test_golden_yields_the_question_once():
    assert await drain(GoldenPlayer("next?")) == [UserTurn(content="next?", stop="script_end")]


def test_players_record_nothing():
    assert ScriptedPlayer("hi", []).record({}) == {}
    assert GoldenPlayer("hi").record({}) == {}


async def test_player_for_picks_by_mode():
    scripted = ConversationSpec.model_validate({"user": {"mode": "scripted", "turns": ["b"]}})
    golden = ConversationSpec.model_validate(
        {
            "user": {"mode": "golden"},
            "history": [
                {"role": "user", "content": "a"},
                {"role": "assistant", "content": "b"},
            ],
        }
    )
    assert [t.content for t in await drain(player_for(scripted, {"question": "q"}))] == ["q", "b"]
    assert isinstance(player_for(golden, {"question": "q"}), GoldenPlayer)


@pytest.mark.parametrize("case_input", [{}, {"question": ""}, {"question": "  "}, {"question": 3}])
def test_player_for_refuses_a_missing_question(case_input):
    spec = ConversationSpec.model_validate({"user": {"mode": "scripted"}})
    with pytest.raises(ValueError, match="input.question"):
        player_for(spec, case_input)
