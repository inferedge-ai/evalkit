import json
from dataclasses import replace

import pytest

from evalkit.contracts.atif import Step
from evalkit.core.conversation.transport import Message
from evalkit.core.evaluators import trajectory_reader as reader
from evalkit.core.turn_view import PlacedStep, Turn, TurnView


def tool_step(step_id: int, name: str, result: str | None, *, error: bool = False) -> Step:
    observation = (
        {
            "results": [
                {
                    "source_call_id": f"c{step_id}",
                    "content": result,
                    **({"extra": {"is_error": True}} if error else {}),
                }
            ]
        }
        if result is not None
        else None
    )
    return Step.model_validate(
        {
            "step_id": step_id,
            "source": "agent",
            "tool_calls": [
                {"tool_call_id": f"c{step_id}", "function_name": name, "arguments": {"q": step_id}}
            ],
            "observation": observation,
        }
    )


def turn_view(unassigned=(), history=()) -> TurnView:
    return TurnView(
        turns=(
            Turn(
                1,
                "What was FY2024 revenue?",
                ("It was $3.52B.",),
                (),
                (
                    PlacedStep("main", tool_step(2, "fetch", "Revenue 3,522,776,000 in FY2024")),
                    PlacedStep("main", tool_step(3, "fetch", "Revenue table, revenue by segment")),
                    PlacedStep("helper", tool_step(1, "lookup", "helper revenue 42")),
                ),
            ),
            Turn(
                2,
                "And FY2023?",
                ("$2.99B.",),
                (),
                (PlacedStep("main", tool_step(5, "price", "2,994,105,000", error=True)),),
            ),
        ),
        history=history,
        alignment="stored",
        unassigned_steps=unassigned,
    )


def open_turn(view: TurnView, index: int, *, include_subagents: bool, page: int = 1) -> str:
    pages = reader.turn_pages(view, index, include_subagents=include_subagents)
    return pages if isinstance(pages, str) else reader.page_text(pages, page)


def parse(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines()]


def test_the_earlier_conversation_can_be_read_in_full():
    long = "x" * (reader.PREVIEW_CHARS + 50)
    lines = parse(reader.open_history(turn_view(history=(Message(role="user", content=long),))))
    assert lines == [
        {"page": 1, "pages": 1},
        {"history": True, "role": "user", "content": long},
    ]
    assert reader.open_history(turn_view()) == "there is no earlier conversation"


def test_list_turns_summarises_each_turn_without_results():
    lines = parse(reader.list_turns(turn_view(), include_subagents=False))
    assert lines[0] == {"page": 1, "pages": 1}
    assert lines[1] == {
        "turn": 1,
        "user": "What was FY2024 revenue?",
        "steps": 2,
        "tools": {"fetch": 2},
        "shown": "It was $3.52B.",
    }
    assert lines[2]["tools"] == {"price": 1}
    assert "3,522,776,000" not in reader.list_turns(turn_view(), include_subagents=False)


def test_list_turns_counts_subagent_steps_only_when_asked():
    lines = parse(reader.list_turns(turn_view(), include_subagents=True))
    assert lines[1]["steps"] == 3
    assert lines[1]["tools"] == {"fetch": 2, "lookup": 1}


def test_list_turns_previews_long_text_and_history():
    long = "x" * (reader.PREVIEW_CHARS + 10)
    view = turn_view(history=(Message(role="user", content=long),))
    lines = parse(reader.list_turns(view, include_subagents=False))
    assert lines[1]["history"] is True
    assert lines[1]["content"].endswith(f"[cut at {reader.PREVIEW_CHARS} characters]")


def test_list_turns_names_the_unplaced_steps_as_turn_zero():
    view = turn_view(unassigned=(PlacedStep("main", tool_step(9, "fetch", "late")),))
    lines = parse(reader.list_turns(view, include_subagents=False))
    assert lines[-1]["turn"] == reader.UNPLACED_TURN
    assert lines[-1]["steps"] == 1


def test_open_turn_shows_the_full_steps_of_one_turn():
    lines = parse(open_turn(turn_view(), 1, include_subagents=False))
    assert lines[1] == {"turn": 1, "role": "user", "content": "What was FY2024 revenue?"}
    assert lines[2]["step"] == "main:2"
    assert lines[2]["result"] == "Revenue 3,522,776,000 in FY2024"
    assert lines[-1] == {"turn": 1, "role": "assistant", "content": "It was $3.52B."}
    assert '"helper:' not in open_turn(turn_view(), 1, include_subagents=False)


def test_open_turn_marks_failed_calls():
    lines = parse(open_turn(turn_view(), 2, include_subagents=False))
    assert lines[2]["error"] is True


def test_open_turn_includes_subagents_when_asked():
    text = open_turn(turn_view(), 1, include_subagents=True)
    assert '"helper:1"' in text


def test_open_turn_refuses_a_turn_that_does_not_exist():
    assert open_turn(turn_view(), 7, include_subagents=False) == (
        "turn 7 does not exist: the turns are 1 to 2"
    )


def test_open_turn_zero_shows_the_unplaced_steps():
    view = turn_view(unassigned=(PlacedStep("main", tool_step(9, "fetch", "late")),))
    lines = parse(open_turn(view, 0, include_subagents=False))
    assert lines[1]["turn"] is None
    assert lines[1]["result"] == "late"
    assert open_turn(turn_view(), 0, include_subagents=False) == ("every step was placed in a turn")


def test_open_turn_pages_a_turn_over_the_page_size(monkeypatch):
    monkeypatch.setattr(reader, "PAGE_CHARS", 150)
    first = parse(open_turn(turn_view(), 1, include_subagents=False))
    assert first[0]["page"] == 1
    pages = first[0]["pages"]
    assert pages > 1
    shown = [
        line
        for page in range(1, pages + 1)
        for line in parse(open_turn(turn_view(), 1, include_subagents=False, page=page))[1:]
    ]
    assert shown == reader.turn_lines(turn_view().turns[0], include_subagents=False)
    assert open_turn(turn_view(), 1, include_subagents=False, page=pages + 1) == (
        f"page {pages + 1} does not exist: there are {pages} pages"
    )


def test_long_results_are_cut_with_a_marker():
    long = "y" * (reader.RESULT_CAP_CHARS + 5)
    view = TurnView(
        turns=(Turn(1, "q", (), (), (PlacedStep("main", tool_step(1, "fetch", long)),)),),
        history=(),
        alignment="stored",
        unassigned_steps=(),
    )
    lines = parse(open_turn(view, 1, include_subagents=False))
    assert lines[2]["result"].endswith(f"[cut at {reader.RESULT_CAP_CHARS} characters]")


def test_search_finds_every_match_ignoring_case_with_its_step():
    lines = parse(reader.search_results(turn_view(), "REVENUE", include_subagents=False))
    assert lines[0] == {"search": "REVENUE", "hits": 3, "shown": 3}
    assert [(h["turn"], h["step"], h["offset"]) for h in lines[1:]] == [
        (1, "main:2", 0),
        (1, "main:3", 0),
        (1, "main:3", 15),
    ]
    assert lines[1]["snippet"] == "Revenue 3,522,776,000 in FY2024"


def test_search_reaches_subagents_and_unplaced_steps_when_present():
    view = turn_view(unassigned=(PlacedStep("main", tool_step(9, "fetch", "late revenue")),))
    lines = parse(reader.search_results(view, "revenue", include_subagents=True))
    steps = {h["step"] for h in lines[1:]}
    assert {"helper:1", "main:9"} <= steps
    assert next(h for h in lines[1:] if h["step"] == "main:9")["turn"] == reader.UNPLACED_TURN


def test_search_cuts_snippets_around_the_match():
    text = "a" * 1000 + "needle" + "b" * 1000
    view = TurnView(
        turns=(Turn(1, "q", (), (), (PlacedStep("main", tool_step(1, "fetch", text)),)),),
        history=(),
        alignment="stored",
        unassigned_steps=(),
    )
    hit = parse(reader.search_results(view, "needle", include_subagents=False))[1]
    assert hit["snippet"] == "a" * reader.SNIPPET_CHARS + "needle" + "b" * reader.SNIPPET_CHARS
    assert hit["offset"] == 1000


def test_search_caps_the_hits_and_says_so(monkeypatch):
    monkeypatch.setattr(reader, "MAX_HITS", 2)
    lines = parse(reader.search_results(turn_view(), "revenue", include_subagents=False))
    assert lines[0] == {"search": "revenue", "hits": 3, "shown": 2}
    assert len(lines) == 4
    assert "more hits than shown" in lines[-1]["note"]


def test_search_skips_calls_without_a_result():
    steps = (
        PlacedStep("main", tool_step(1, "fetch", None)),
        PlacedStep("main", tool_step(2, "fetch", "fetch ok")),
    )
    view = TurnView(
        turns=(Turn(1, "q", (), (), steps),),
        history=(),
        alignment="stored",
        unassigned_steps=(),
    )
    lines = parse(reader.search_results(view, "fetch", include_subagents=False))
    assert [h["step"] for h in lines[1:]] == ["main:2"]


def test_search_snippet_stops_at_the_start_of_the_result():
    hit = parse(reader.search_results(turn_view(), "3,522", include_subagents=False))[1]
    assert hit["offset"] == 8
    assert hit["snippet"] == "Revenue 3,522,776,000 in FY2024"


@pytest.mark.parametrize("page", [0, -1, 2])
def test_a_page_out_of_range_is_refused_in_words(page):
    answer = f"page {page} does not exist: there are 1 pages"
    assert reader.list_turns(turn_view(), include_subagents=False, page=page) == answer
    assert open_turn(turn_view(), 1, include_subagents=False, page=page) == answer


@pytest.mark.parametrize("index", [-3, 10**9])
def test_any_turn_number_gets_an_answer(index):
    assert open_turn(turn_view(), index, include_subagents=False).startswith(
        f"turn {index} does not exist"
    )


def test_an_empty_view_lists_one_empty_page():
    view = TurnView(turns=(), history=(), alignment="stored", unassigned_steps=())
    assert parse(reader.list_turns(view, include_subagents=False)) == [{"page": 1, "pages": 1}]


def long_view(long: str, step: Step | None = None, history=()) -> TurnView:
    steps = () if step is None else (PlacedStep("main", step),)
    return TurnView(
        turns=(Turn(1, long, (long,), (), steps),),
        history=history,
        alignment="stored",
        unassigned_steps=(),
    )


def every_page(read) -> list[list[dict]]:
    pages = parse(read(page=1))[0]["pages"]
    return [parse(read(page=page))[1:] for page in range(1, pages + 1)]


def test_a_line_over_the_page_size_is_cut_in_the_list_of_turns(monkeypatch):
    monkeypatch.setattr(reader, "PAGE_CHARS", 500)
    monkeypatch.setattr(reader, "RESULT_CAP_CHARS", 100)
    lines = parse(reader.list_turns(long_view("w" * 2000), include_subagents=False))
    assert lines[1]["user"] == "w" * 100 + " [cut at 100 characters]"


def test_a_message_over_the_page_size_is_read_whole_in_parts(monkeypatch):
    monkeypatch.setattr(reader, "PAGE_CHARS", 500)
    monkeypatch.setattr(reader, "RESULT_CAP_CHARS", 100)
    long = " ".join(str(number) for number in range(600))
    view = long_view(long, history=(Message(role="user", content=long),))

    pages = every_page(lambda page: open_turn(view, 1, include_subagents=False, page=page))
    lines = [line for page in pages for line in page]
    for role in ("user", "assistant"):
        parts = [line for line in lines if line["role"] == role]
        assert "".join(line["content"] for line in parts) == long
        assert [line["part"] for line in parts] == list(range(1, len(parts) + 1))
        assert {line["parts"] for line in parts} == {len(parts)}
    assert max(len(json.dumps(page)) for page in pages) < 700

    earlier = every_page(lambda page: reader.open_history(view, page=page))
    assert "".join(line["content"] for page in earlier for line in page) == long


def test_long_arguments_are_read_whole_beside_their_result(monkeypatch):
    monkeypatch.setattr(reader, "PAGE_CHARS", 900)
    monkeypatch.setattr(reader, "RESULT_CAP_CHARS", 400)
    step = tool_step(1, "save", "r" * 350)
    step.tool_calls[0].arguments = {"text": "é" * 1500}
    view = long_view("q", step)
    pages = every_page(lambda page: open_turn(view, 1, include_subagents=False, page=page))
    lines = [line for page in pages for line in page if "tool" in line]
    assert json.loads("".join(line.get("args", "") for line in lines)) == {"text": "é" * 1500}
    assert [line["result"] for line in lines if "result" in line] == ["r" * 350]
    assert {(line["step"], line["tool"]) for line in lines} == {("main:1", "save")}


def test_open_turn_zero_says_when_only_subagent_steps_are_outside_turns():
    view = turn_view(unassigned=(PlacedStep("helper", tool_step(9, "lookup", "late")),))
    assert open_turn(view, 0, include_subagents=False) == reader._SUBAGENTS_ONLY
    assert '"helper:9"' in open_turn(view, 0, include_subagents=True)


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("  ", "give the text to search for"),
        ("z" * (reader.MAX_QUERY_CHARS + 1), "the search text is limited to 200 characters"),
    ],
)
def test_search_refuses_empty_or_long_text(text, answer):
    assert reader.search_results(turn_view(), text, include_subagents=False) == answer


def test_a_turn_opened_by_a_tool_answer_names_the_tool():
    turn = Turn(
        index=2,
        user="Tuesday",
        shown=(),
        tool_calls=(),
        steps=(),
        started_at=None,
        wall_ms=None,
        asked_by="ask_person",
    )
    assert reader.turn_lines(turn, include_subagents=False) == [
        {"turn": 2, "role": "user", "content": "Tuesday", "via": "ask_person"}
    ]


def test_a_system_message_after_a_form_answer_is_not_taken_for_the_opening_prompt():
    told = Step.model_validate({"step_id": 9, "source": "system", "message": "it was refused"})
    turn = Turn(1, "yes", ("ok",), (), (PlacedStep("main", told),))
    answered = replace(turn, asked_by="ask_person")
    assert reader.told_by_system(turn) == []
    [line] = [
        line
        for line in reader.turn_lines(answered, include_subagents=False, system_cap=5)
        if line.get("source") == "system"
    ]
    assert line["message"].startswith("it wa [cut")


def test_list_turns_gives_the_words_of_a_turn_in_full():
    long = "x" * (reader.PREVIEW_CHARS + 50) + " it is not live yet"
    view = turn_view()
    first = replace(view.turns[0], user=long, shown=(long, "done"))
    lines = parse(
        reader.list_turns(replace(view, turns=(first, *view.turns[1:])), include_subagents=False)
    )
    listed = next(line for line in lines if line.get("turn") == 1)
    assert listed["user"] == long
    assert listed["shown"] == f"{long}\ndone"
