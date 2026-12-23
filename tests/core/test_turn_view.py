import tracemalloc
from datetime import UTC, datetime

from evalkit.contracts.atif import validate_trajectory
from evalkit.contracts.harness import Provides
from evalkit.core.conversation.record import MAX_MESSAGE_CHARS, ConversationRecord
from evalkit.core.conversation.transport import Message
from evalkit.core.evaluators.base import EvalContext
from evalkit.core.trajectory import TrajectoryView
from evalkit.core.turn_view import ToolCallView, UserFacingTools, build_turn_view, render_turns

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def stamp(seconds: int) -> str:
    return datetime(2026, 1, 1, 12, 0, seconds, tzinfo=UTC).isoformat()


def record(*messages: tuple[str, str], history_len: int = 0, **extra) -> ConversationRecord:
    return ConversationRecord(
        turns=sum(1 for role, _ in messages[history_len:] if role == "user"),
        max_turns=5,
        ended_by="script_end",
        mode="scripted",
        history_len=history_len,
        messages=[Message(role=role, content=content) for role, content in messages],
        **extra,
    )


def view(*steps: dict, extra: dict | None = None, subagents: list[dict] | None = None):
    numbered = [{"step_id": i, **step} for i, step in enumerate(steps, 1)]
    doc: dict = {"schema_version": "ATIF-v1.8", "agent": {"name": "chat"}, "steps": numbered}
    if extra is not None:
        doc["extra"] = extra
    if subagents is not None:
        doc["subagent_trajectories"] = subagents
    return TrajectoryView(validate_trajectory(doc))


def sub(trajectory_id: str, *steps: dict) -> dict:
    numbered = [{"step_id": i, **step} for i, step in enumerate(steps, 1)]
    return {"schema_version": "ATIF-v1.8", "trajectory_id": trajectory_id, "steps": numbered}


def call(call_id: str, name: str, **arguments) -> dict:
    return {"tool_call_id": call_id, "function_name": name, "arguments": arguments}


def result(call_id: str, content: str, *, error: bool = False) -> dict:
    found: dict = {"source_call_id": call_id, "content": content}
    if error:
        found["extra"] = {"is_error": True}
    return found


TWO_TURNS = (("user", "hi"), ("assistant", "hello"), ("user", "price?"), ("assistant", "42"))


def test_nothing_to_view():
    assert build_turn_view(None, None) is None


def test_record_only_numbers_turns_after_history():
    turn_view = build_turn_view(
        record(("user", "earlier"), ("assistant", "golden"), *TWO_TURNS, history_len=2), None
    )
    assert turn_view is not None
    assert turn_view.alignment == "no_trajectory"
    assert [m.content for m in turn_view.history] == ["earlier", "golden"]
    assert [(t.index, t.user, t.shown) for t in turn_view.turns] == [
        (1, "hi", ("hello",)),
        (2, "price?", ("42",)),
    ]
    assert turn_view.turns[0].tool_calls == ()


def test_unanswered_turn_and_split_replies():
    turn_view = build_turn_view(
        record(("user", "a"), ("assistant", "one"), ("assistant", "two"), ("user", "b")), None
    )
    assert turn_view is not None
    assert [t.shown for t in turn_view.turns] == [("one", "two"), ()]


def test_stored_boundaries_give_mid_turn_messages_and_tool_calls():
    steps = view(
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "hello"},
        {"source": "user", "message": "price?"},
        {
            "source": "agent",
            "message": "Let me check.",
            "tool_calls": [call("c1", "lookup", sku="A")],
            "observation": {"results": [result("c1", "price 42")]},
        },
        {
            "source": "agent",
            "tool_calls": [call("c2", "audit")],
            "observation": {"results": [result("c2", "denied", error=True)]},
        },
        {"source": "agent", "message": "42"},
        extra={
            "conversation_turns": [
                {"turn": 1, "run_id": "r1", "first_step_id": 1},
                {"turn": 2, "run_id": "r2", "first_step_id": 3},
            ]
        },
    )
    turn_view = build_turn_view(record(*TWO_TURNS), steps)
    assert turn_view is not None
    assert turn_view.alignment == "stored"
    second = turn_view.turns[1]
    assert second.shown == ("Let me check.", "42")
    assert second.tool_calls == (
        ToolCallView(
            name="lookup",
            args={"sku": "A"},
            result_text="price 42",
            is_error=False,
            step_id=4,
            agent="main",
        ),
        ToolCallView(
            name="audit", args={}, result_text="denied", is_error=True, step_id=5, agent="main"
        ),
    )
    assert [s.step.step_id for s in second.steps] == [3, 4, 5, 6]
    assert turn_view.unassigned_steps == ()


def test_recorded_reply_missing_from_steps_is_still_shown():
    steps = view(
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "thinking aloud"},
        {"source": "user", "message": "price?"},
        {"source": "agent", "message": "42"},
    )
    turn_view = build_turn_view(record(*TWO_TURNS), steps)
    assert turn_view is not None
    assert turn_view.alignment == "user_steps"
    assert turn_view.turns[0].shown == ("thinking aloud", "hello")
    assert turn_view.turns[1].shown == ("42",)


def test_cut_reply_is_not_shown_twice():
    long = "word " * 5000
    rec = record(("user", "go"), ("assistant", long[:MAX_MESSAGE_CHARS]), truncated=True)
    turn_view = build_turn_view(
        rec, view({"source": "user", "message": "go"}, {"source": "agent", "message": long})
    )
    assert turn_view is not None
    assert turn_view.truncated is True
    assert turn_view.turns[0].shown == (long,)


def test_reply_joining_several_step_texts_is_not_shown_twice():
    steps = view(
        {"source": "user", "message": "go"},
        {"source": "agent", "message": "Checking..."},
        {"source": "agent", "message": "Done."},
    )
    turn_view = build_turn_view(
        record(("user", "go"), ("assistant", "Checking...\n\nDone.")), steps
    )
    assert turn_view is not None
    assert turn_view.turns[0].shown == ("Checking...", "Done.")


def test_a_long_turn_is_matched_without_joining_every_run():
    texts = [f"{i:03d} " + "x" * 996 for i in range(300)]
    steps = view(
        {"source": "user", "message": "go"},
        *({"source": "agent", "message": text} for text in texts),
    )
    rec = record(("user", "go"), ("assistant", f"{texts[-2]}\n\n{texts[-1]}"))
    tracemalloc.start()
    try:
        turn_view = build_turn_view(rec, steps)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert turn_view is not None
    assert turn_view.turns[0].shown == tuple(texts)
    assert peak < 20_000_000


def test_a_cut_reply_longer_than_the_step_texts_is_still_shown():
    cut = "a" * MAX_MESSAGE_CHARS
    steps = view({"source": "user", "message": "go"}, {"source": "agent", "message": "a" * 10})
    turn_view = build_turn_view(record(("user", "go"), ("assistant", cut), truncated=True), steps)
    assert turn_view is not None
    assert turn_view.turns[0].shown == ("a" * 10, cut)


def test_counts_that_disagree_fall_back_to_the_record():
    steps = view(
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "hello", "tool_calls": [call("c1", "lookup")]},
    )
    turn_view = build_turn_view(record(*TWO_TURNS), steps)
    assert turn_view is not None
    assert turn_view.alignment == "unknown"
    assert [t.shown for t in turn_view.turns] == [("hello",), ("42",)]
    assert all(t.tool_calls == () and t.steps == () for t in turn_view.turns)
    assert [s.step.step_id for s in turn_view.unassigned_steps] == [1, 2]


def test_steps_before_the_first_turn_are_unassigned_but_system_steps_dropped():
    steps = view(
        {"source": "system", "message": "be brief"},
        {"source": "agent", "message": "warming up"},
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "hello"},
    )
    turn_view = build_turn_view(record(("user", "hi"), ("assistant", "hello")), steps)
    assert turn_view is not None
    assert [s.step.message for s in turn_view.unassigned_steps] == ["warming up"]


def test_steps_marked_unassigned_are_not_placed():
    steps = view(
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "hello"},
        {"source": "agent", "tool_calls": [call("c1", "late")]},
        extra={
            "conversation_turns": [{"turn": 1, "run_id": None, "first_step_id": 1}],
            "conversation_unassigned_step_ids": [3],
        },
    )
    turn_view = build_turn_view(record(("user", "hi"), ("assistant", "hello")), steps)
    assert turn_view is not None
    assert turn_view.turns[0].tool_calls == ()
    assert [s.step.step_id for s in turn_view.unassigned_steps] == [3]


def test_subagent_steps_placed_by_stored_turn_then_by_timestamp():
    steps = view(
        {"source": "user", "message": "hi", "timestamp": stamp(0)},
        {"source": "agent", "message": "hello"},
        {"source": "user", "message": "price?", "timestamp": stamp(10)},
        {"source": "agent", "message": "42"},
        extra={"conversation_subagent_turns": {"pinned": 1}},
        subagents=[
            sub(
                "pinned",
                {"source": "agent", "tool_calls": [call("p1", "early")], "timestamp": stamp(30)},
            ),
            sub(
                "stamped",
                {"source": "agent", "tool_calls": [call("s1", "fetch")], "timestamp": stamp(12)},
                {"source": "agent", "message": "sub text", "timestamp": stamp(13)},
                {"source": "agent", "tool_calls": [call("s2", "lost")]},
            ),
        ],
    )
    turn_view = build_turn_view(record(*TWO_TURNS), steps)
    assert turn_view is not None
    first, second = turn_view.turns
    assert [(c.name, c.agent) for c in first.tool_calls] == [("early", "pinned")]
    assert [(c.name, c.agent) for c in second.tool_calls] == [("fetch", "stamped")]
    assert second.shown == ("42",)
    assert [(s.agent, s.step.step_id) for s in turn_view.unassigned_steps] == [("stamped", 3)]


def test_record_start_times_win_over_step_stamps():
    steps = view(
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "hello"},
        {"source": "user", "message": "price?"},
        {"source": "agent", "message": "42"},
        subagents=[
            sub("s", {"source": "agent", "tool_calls": [call("c", "x")], "timestamp": stamp(5)})
        ],
    )
    rec = record(
        *TWO_TURNS,
        turn_started_at=[T0, datetime(2026, 1, 1, 12, 0, 4, tzinfo=UTC)],
        turn_wall_ms=[900, 1200],
    )
    turn_view = build_turn_view(rec, steps)
    assert turn_view is not None
    assert [len(t.tool_calls) for t in turn_view.turns] == [0, 1]
    assert [(t.started_at, t.wall_ms) for t in turn_view.turns] == [
        (T0, 900),
        (datetime(2026, 1, 1, 12, 0, 4, tzinfo=UTC), 1200),
    ]


def test_trajectory_only_splits_on_user_steps():
    turn_view = build_turn_view(
        None,
        view(
            {"source": "system", "message": "be brief"},
            {"source": "user", "message": "first"},
            {"source": "agent", "message": "one"},
            {"source": "user", "message": [{"type": "text", "text": "second"}]},
            {"source": "agent", "message": "two"},
            {"source": "agent", "message": "more"},
        ),
    )
    assert turn_view is not None
    assert turn_view.alignment == "user_steps"
    assert [(t.user, t.shown) for t in turn_view.turns] == [
        ("first", ("one",)),
        ("second", ("two", "more")),
    ]


def test_trajectory_only_leaves_marked_unassigned_steps_out_of_the_last_turn():
    turn_view = build_turn_view(
        None,
        view(
            {"source": "user", "message": "first"},
            {"source": "agent", "message": "one"},
            {"source": "user", "message": "second"},
            {"source": "agent", "message": "two"},
            {"source": "agent", "message": "unsure"},
            extra={"conversation_unassigned_step_ids": [5]},
        ),
    )
    assert turn_view is not None
    assert [t.shown for t in turn_view.turns] == [("one",), ("two",)]
    assert [p.step.message for p in turn_view.unassigned_steps] == ["unsure"]


def test_trajectory_without_user_steps_has_no_turns():
    turn_view = build_turn_view(None, view({"source": "agent", "message": "unprompted"}))
    assert turn_view is not None
    assert turn_view.turns == ()


def test_render():
    turn_view = build_turn_view(
        record(
            ("user", "earlier"),
            ("assistant", "golden"),
            ("user", "hi"),
            ("assistant", "one"),
            ("assistant", "two"),
            ("user", "bye"),
            history_len=2,
        ),
        None,
    )
    assert turn_view is not None
    assert turn_view.render() == "\n".join(
        [
            '{"history": true, "role": "user", "content": "earlier"}',
            '{"history": true, "role": "assistant", "content": "golden"}',
            '{"turn": 1, "role": "user", "content": "hi"}',
            '{"turn": 1, "role": "assistant", "content": "one"}',
            '{"turn": 1, "role": "assistant", "content": "two"}',
            '{"turn": 2, "role": "user", "content": "bye"}',
        ]
    )
    assert turn_view.render(include_history=False).startswith('{"turn": 1,')


def test_short_reply_that_starts_a_longer_step_text_is_still_shown():
    turn_view = build_turn_view(
        record(("user", "go"), ("assistant", "OK")),
        view({"source": "user", "message": "go"}, {"source": "agent", "message": "OK, running"}),
    )
    assert turn_view is not None
    assert turn_view.turns[0].shown == ("OK, running", "OK")


def test_empty_recorded_reply_is_not_shown():
    turn_view = build_turn_view(
        record(("user", "go"), ("assistant", "")),
        view({"source": "user", "message": "go"}),
    )
    assert turn_view is not None
    assert turn_view.turns[0].shown == ()


def test_record_without_messages_has_no_turns():
    turn_view = build_turn_view(record(), view({"source": "agent", "message": "stray"}))
    assert turn_view is not None
    assert turn_view.turns == ()
    assert [s.step.message for s in turn_view.unassigned_steps] == ["stray"]


def test_stored_boundaries_need_not_start_at_step_one():
    steps = view(
        {"source": "system", "message": "rules"},
        {"source": "agent", "message": "preamble"},
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "hello"},
        extra={"conversation_turns": [{"turn": 1, "run_id": None, "first_step_id": 3}]},
    )
    turn_view = build_turn_view(record(("user", "hi"), ("assistant", "hello")), steps)
    assert turn_view is not None
    assert turn_view.alignment == "stored"
    assert [s.step.step_id for s in turn_view.turns[0].steps] == [3, 4]
    assert [s.step.step_id for s in turn_view.unassigned_steps] == [2]


def test_boundaries_that_do_not_increase_are_ignored():
    steps = view(
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "hello"},
        {"source": "user", "message": "price?"},
        {"source": "agent", "message": "42"},
        extra={
            "conversation_turns": [
                {"turn": 1, "run_id": None, "first_step_id": 1},
                {"turn": 2, "run_id": None, "first_step_id": 1},
            ]
        },
    )
    turn_view = build_turn_view(record(*TWO_TURNS), steps)
    assert turn_view is not None
    assert turn_view.alignment == "user_steps"


def test_unknown_alignment_places_no_subagent_steps():
    steps = view(
        {"source": "user", "message": "hi"},
        extra={"conversation_subagent_turns": {"s": 1}},
        subagents=[sub("s", {"source": "agent", "tool_calls": [call("c", "x")]})],
    )
    rec = record(*TWO_TURNS, turn_started_at=[T0, T0.replace(second=4)])
    turn_view = build_turn_view(rec, steps)
    assert turn_view is not None
    assert turn_view.alignment == "unknown"
    assert all(t.tool_calls == () for t in turn_view.turns)
    assert ("s", 1) in [(s.agent, s.step.step_id) for s in turn_view.unassigned_steps]


def test_bad_pins_and_ids_are_not_trusted():
    steps = view(
        {"source": "user", "message": "hi", "timestamp": stamp(0)},
        {"source": "agent", "message": "hello"},
        extra={
            "conversation_subagent_turns": {"flag": True, "far": 99},
            "conversation_unassigned_step_ids": [[2]],
        },
        subagents=[
            sub("flag", {"source": "agent", "tool_calls": [call("a", "x")]}),
            sub("far", {"source": "agent", "tool_calls": [call("b", "y")]}),
        ],
    )
    turn_view = build_turn_view(record(("user", "hi"), ("assistant", "hello")), steps)
    assert turn_view is not None
    assert turn_view.turns[0].tool_calls == ()
    assert turn_view.turns[0].shown == ("hello",)
    assert [s.agent for s in turn_view.unassigned_steps] == ["flag", "far"]


def test_naive_start_times_are_read_as_utc():
    steps = view(
        {"source": "user", "message": "hi"},
        {"source": "agent", "message": "hello"},
        subagents=[
            sub("s", {"source": "agent", "tool_calls": [call("c", "x")], "timestamp": stamp(5)})
        ],
    )
    rec = record(("user", "hi"), ("assistant", "hello"), turn_started_at=[datetime(2026, 1, 1, 12)])
    turn_view = build_turn_view(rec, steps)
    assert turn_view is not None
    assert [c.name for c in turn_view.turns[0].tool_calls] == ["x"]


def test_start_times_out_of_order_fall_back_to_step_stamps():
    steps = view(
        {"source": "user", "message": "hi", "timestamp": stamp(0)},
        {"source": "agent", "message": "hello"},
        {"source": "user", "message": "price?", "timestamp": stamp(10)},
        {"source": "agent", "message": "42"},
    )
    rec = record(*TWO_TURNS, turn_started_at=[T0.replace(second=9), T0])
    turn_view = build_turn_view(rec, steps)
    assert turn_view is not None
    assert [t.started_at for t in turn_view.turns] == [T0, T0.replace(second=10)]


def test_eval_context_builds_the_turn_view_once_from_its_conversation():
    ctx = EvalContext(
        case=None,
        answer="42",
        trajectory_view=None,
        wall_ms=0,
        judge_cfg=None,
        conversation=record(*TWO_TURNS),
    )
    assert ctx.turn_view is not None
    assert [t.user for t in ctx.turn_view.turns] == ["hi", "price?"]
    assert ctx.turn_view is ctx.turn_view


def test_eval_context_without_conversation_or_trajectory_has_no_turn_view():
    ctx = EvalContext(case=None, answer="", trajectory_view=None, wall_ms=0, judge_cfg=None)
    assert ctx.turn_view is None


ASKING = UserFacingTools(user_input=frozenset({"ask_person"}))
SHOWING = UserFacingTools(shown_content=frozenset({"show_card"}))


def asked_steps(answer: dict) -> TrajectoryView:
    return view(
        {"source": "user", "message": "book a table"},
        {
            "source": "agent",
            "message": "Sure.",
            "tool_calls": [call("c1", "ask_person", question="Which day?")],
            "observation": {"results": [answer]},
            "timestamp": stamp(5),
        },
        {
            "source": "agent",
            "tool_calls": [call("c2", "book", day="Tuesday")],
            "observation": {"results": [result("c2", "booked")]},
            "timestamp": stamp(9),
        },
        {"source": "agent", "message": "Booked for Tuesday.", "timestamp": stamp(10)},
        extra={"conversation_turns": [{"turn": 1, "run_id": "r1", "first_step_id": 1}]},
    )


ASKED = (("user", "book a table"), ("assistant", "Booked for Tuesday."))


def test_without_declared_tools_the_question_stays_inside_the_turn():
    turn_view = build_turn_view(record(*ASKED), asked_steps(result("c1", "Tuesday")))
    assert turn_view is not None
    assert [(t.index, t.user, t.shown) for t in turn_view.turns] == [
        (1, "book a table", ("Sure.", "Booked for Tuesday."))
    ]


def test_a_user_input_answer_starts_a_new_turn():
    turn_view = build_turn_view(record(*ASKED), asked_steps(result("c1", "Tuesday")), ASKING)
    assert turn_view is not None
    first, second = turn_view.turns
    assert (first.index, first.user, first.shown, first.asked_by) == (
        1,
        "book a table",
        ("Sure.", "Which day?"),
        None,
    )
    assert (second.index, second.user, second.shown, second.asked_by) == (
        2,
        "Tuesday",
        ("Booked for Tuesday.",),
        "ask_person",
    )
    assert [c.name for c in first.tool_calls] == ["ask_person"]
    assert [c.name for c in second.tool_calls] == ["book"]
    assert second.started_at == datetime(2026, 1, 1, 12, 0, 9, tzinfo=UTC)
    assert first.wall_ms is None and second.wall_ms is None


def test_an_unanswered_or_failed_question_keeps_one_turn():
    for answer in (result("c1", "timed out", error=True), result("c1", "  ")):
        turn_view = build_turn_view(record(*ASKED), asked_steps(answer), ASKING)
        assert turn_view is not None
        assert [(t.user, t.shown) for t in turn_view.turns] == [
            ("book a table", ("Sure.", "Which day?", "Booked for Tuesday."))
        ]


def test_turns_after_an_answer_are_renumbered():
    steps = view(
        {"source": "user", "message": "book a table"},
        {
            "source": "agent",
            "tool_calls": [call("c1", "ask_person", question="Which day?")],
            "observation": {"results": [result("c1", "Tuesday")]},
        },
        {"source": "agent", "message": "Booked."},
        {"source": "user", "message": "thanks"},
        {"source": "agent", "message": "You are welcome."},
        extra={
            "conversation_turns": [
                {"turn": 1, "run_id": "r1", "first_step_id": 1},
                {"turn": 2, "run_id": "r2", "first_step_id": 4},
            ]
        },
    )
    messages = (
        *ASKED[:1],
        ("assistant", "Booked."),
        ("user", "thanks"),
        ("assistant", "You are welcome."),
    )
    turn_view = build_turn_view(record(*messages), steps, ASKING)
    assert turn_view is not None
    assert [(t.index, t.user, t.asked_by) for t in turn_view.turns] == [
        (1, "book a table", None),
        (2, "Tuesday", "ask_person"),
        (3, "thanks", None),
    ]


def test_shown_content_joins_the_turn_in_order():
    steps = view(
        {"source": "user", "message": "compare plans"},
        {
            "source": "agent",
            "message": "Here they are.",
            "tool_calls": [
                call("c1", "show_card", body="Plan A: 10 USD"),
                call("c2", "show_card", title="Plan B", price=20),
                call("c3", "lookup", sku="A"),
            ],
            "observation": {"results": [result("c1", "shown"), result("c3", "ok")]},
        },
        {"source": "agent", "message": "A is cheaper."},
        extra={"conversation_turns": [{"turn": 1, "run_id": "r1", "first_step_id": 1}]},
    )
    messages = (("user", "compare plans"), ("assistant", "Here they are. A is cheaper."))
    turn_view = build_turn_view(record(*messages), steps, SHOWING)
    assert turn_view is not None
    (turn,) = turn_view.turns
    assert turn.shown == (
        "Here they are.",
        "Plan A: 10 USD",
        '{"title": "Plan B", "price": 20}',
        "A is cheaper.",
    )
    assert turn.asked_by is None and turn.wall_ms is None


def test_recorded_replies_missing_from_steps_stay_on_the_last_part():
    turn_view = build_turn_view(
        record(
            ("user", "book a table"), ("assistant", "Booked for Tuesday."), ("assistant", "Bye.")
        ),
        asked_steps(result("c1", "Tuesday")),
        ASKING,
    )
    assert turn_view is not None
    assert turn_view.turns[-1].shown == ("Booked for Tuesday.", "Bye.")


def test_subagent_steps_follow_the_part_they_ran_in():
    steps = view(
        {"source": "user", "message": "book a table", "timestamp": stamp(0)},
        {
            "source": "agent",
            "tool_calls": [call("c1", "ask_person", question="Which day?")],
            "observation": {"results": [result("c1", "Tuesday")]},
            "timestamp": stamp(5),
        },
        {"source": "agent", "message": "Booked.", "timestamp": stamp(20)},
        extra={"conversation_turns": [{"turn": 1, "run_id": "r1", "first_step_id": 1}]},
        subagents=[
            sub("early", {"source": "agent", "message": "checking", "timestamp": stamp(2)}),
            sub("late", {"source": "agent", "message": "reserving", "timestamp": stamp(25)}),
        ],
    )
    messages = (("user", "book a table"), ("assistant", "Booked."))
    turn_view = build_turn_view(record(*messages), steps, ASKING)
    assert turn_view is not None
    agents = [[p.agent for p in t.steps] for t in turn_view.turns]
    assert agents == [["main", "main", "early"], ["main", "late"]]


def test_the_answered_turn_renders_who_asked():
    turn_view = build_turn_view(record(*ASKED), asked_steps(result("c1", "Tuesday")), ASKING)
    assert turn_view is not None
    assert render_turns(turn_view.turns, tools=True).splitlines() == [
        '{"turn": 1, "role": "user", "content": "book a table"}',
        '{"turn": 1, "tools": ["ask_person"]}',
        '{"turn": 1, "role": "assistant", "content": "Sure."}',
        '{"turn": 1, "role": "assistant", "content": "Which day?"}',
        '{"turn": 2, "role": "user", "content": "Tuesday", "via": "ask_person"}',
        '{"turn": 2, "tools": ["book"]}',
        '{"turn": 2, "role": "assistant", "content": "Booked for Tuesday."}',
    ]


def test_user_steps_alone_split_on_an_answer():
    turn_view = build_turn_view(None, asked_steps(result("c1", "Tuesday")), ASKING)
    assert turn_view is not None
    assert [(t.index, t.user, t.shown, t.asked_by) for t in turn_view.turns] == [
        (1, "book a table", ("Sure.", "Which day?"), None),
        (2, "Tuesday", ("Booked for Tuesday.",), "ask_person"),
    ]


def test_an_answer_as_the_last_step_opens_a_turn_with_no_reply():
    steps = view(
        {"source": "user", "message": "book a table", "timestamp": stamp(0)},
        {
            "source": "agent",
            "tool_calls": [call("c1", "ask_person", question="Which day?")],
            "observation": {"results": [result("c1", "Tuesday")]},
            "timestamp": stamp(5),
        },
        extra={"conversation_turns": [{"turn": 1, "run_id": "r1", "first_step_id": 1}]},
    )
    turn_view = build_turn_view(record(("user", "book a table")), steps, ASKING)
    assert turn_view is not None
    first, second = turn_view.turns
    assert first.shown == ("Which day?",)
    assert (second.user, second.shown, second.steps) == ("Tuesday", (), ())
    assert second.started_at == datetime(2026, 1, 1, 12, 0, 5, tzinfo=UTC)


def test_content_shown_beside_a_question_stays_with_the_question():
    steps = view(
        {"source": "user", "message": "book a table"},
        {
            "source": "agent",
            "message": "Which day?",
            "tool_calls": [
                call("c1", "ask_person", question="Which day?"),
                call("c2", "show_card", body="Open Tuesday to Sunday"),
                call("c3", "show_card"),
            ],
            "observation": {"results": [result("c1", "Tuesday")]},
        },
        {"source": "agent", "message": "Booked."},
        extra={"conversation_turns": [{"turn": 1, "run_id": "r1", "first_step_id": 1}]},
    )
    both = UserFacingTools(frozenset({"ask_person"}), frozenset({"show_card"}))
    messages = (("user", "book a table"), ("assistant", "Which day?"), ("assistant", "Booked."))
    turn_view = build_turn_view(record(*messages), steps, both)
    assert turn_view is not None
    first, second = turn_view.turns
    assert first.shown == ("Which day?", "Open Tuesday to Sunday")
    assert [c.name for c in first.tool_calls] == ["ask_person", "show_card", "show_card"]
    assert (second.user, second.shown, second.tool_calls) == ("Tuesday", ("Booked.",), ())


def test_eval_context_splits_turns_on_the_agent_declared_tools():
    declared = UserFacingTools.declared(Provides(user_input_tools=["ask_person"]))
    ctx = EvalContext(
        case=None,
        answer="Booked for Tuesday.",
        trajectory_view=asked_steps(result("c1", "Tuesday")),
        wall_ms=0,
        judge_cfg=None,
        conversation=record(*ASKED),
        user_facing=declared,
    )
    assert ctx.turn_view is not None
    assert [t.user for t in ctx.turn_view.turns] == ["book a table", "Tuesday"]
