import pytest

from evalkit.cli.admin_commands import _provides
from evalkit.cli.client import ApiError


def test_provides_takes_flags_and_tool_lists():
    parsed = _provides(["thinking=true", "user_input_tools=ask_person,ask_form", "x=false"])
    assert parsed == {
        "thinking": True,
        "user_input_tools": ["ask_person", "ask_form"],
        "x": False,
    }


def test_tool_names_are_trimmed_and_blanks_dropped():
    assert _provides(["user_input_tools= ask_person, ,show_card"]) == {
        "user_input_tools": ["ask_person", "show_card"]
    }


def test_an_empty_tool_list_clears_it():
    assert _provides(["shown_content_tools="]) == {"shown_content_tools": []}


@pytest.mark.parametrize(
    "pair", ["thinking", "thinking=yes", "x=a,b", "user_input_tools=true", "thinking=a,b"]
)
def test_provides_refuses_other_values(pair):
    with pytest.raises(ApiError, match="key=true"):
        _provides([pair])
