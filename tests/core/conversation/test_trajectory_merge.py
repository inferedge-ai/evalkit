from datetime import UTC, datetime, timedelta

import pytest

from evalkit.contracts.atif import Trajectory, validate_trajectory
from evalkit.contracts.enums import TrajectoryStatus
from evalkit.core.conversation.trajectory_merge import (
    TurnMark,
    TurnTrajectory,
    align_turns,
    merge_turns,
)


def traj(steps, *, metrics=None, subagents=None, agent="bot"):
    return Trajectory.model_validate(
        {
            "schema_version": "ATIF-v1.8",
            "session_id": "per-turn",
            "agent": {"name": agent},
            "steps": [
                {"step_id": i + 1, "source": source, "message": message}
                for i, (source, message) in enumerate(steps)
            ],
            "final_metrics": metrics,
            "subagent_trajectories": subagents,
        }
    )


def turn(n, user, steps, **kwargs):
    return TurnTrajectory(
        turn=n, run_id=f"r{n}", user=user, answer=None, trajectory=traj(steps, **kwargs)
    )


def test_steps_are_renumbered_and_user_steps_inserted():
    merged, status, note = merge_turns(
        [
            turn(1, "hi", [("agent", "hello")]),
            turn(2, "more", [("system", "ctx"), ("agent", "sure"), ("agent", "done")]),
        ],
        "s1",
    )
    assert [(s.step_id, s.source, s.message) for s in merged.steps] == [
        (1, "user", "hi"),
        (2, "agent", "hello"),
        (3, "system", "ctx"),
        (4, "user", "more"),
        (5, "agent", "sure"),
        (6, "agent", "done"),
    ]
    assert merged.session_id == "s1"
    assert merged.agent is not None and merged.agent.name == "bot"
    assert status is TrajectoryStatus.VALID
    assert note is None
    assert merged.extra == {
        "conversation_turns": [
            {"turn": 1, "run_id": "r1", "first_step_id": 1},
            {"turn": 2, "run_id": "r2", "first_step_id": 3},
        ]
    }


def test_a_turn_that_already_has_its_user_step_gets_no_second_one():
    merged, _, _ = merge_turns(
        [turn(1, "hi", [("user", "hi"), ("agent", "hello")])],
        "s1",
    )
    assert [s.source for s in merged.steps] == ["user", "agent"]


def test_repeated_user_text_keeps_one_user_step_per_turn():
    merged, _, _ = merge_turns(
        [turn(1, "yes", [("agent", "a")]), turn(2, "yes", [("agent", "b")])],
        "s1",
    )
    assert [(s.source, s.message) for s in merged.steps] == [
        ("user", "yes"),
        ("agent", "a"),
        ("user", "yes"),
        ("agent", "b"),
    ]


def test_metrics_are_summed_when_every_turn_has_them():
    first = {"total_prompt_tokens": 3, "total_cost_usd": 0.5}
    second = {"total_prompt_tokens": 4, "total_cost_usd": 0.25}
    merged, _, _ = merge_turns(
        [
            turn(1, "a", [("agent", "x")], metrics=first),
            turn(2, "b", [("agent", "y")], metrics=second),
        ],
        "s1",
    )
    assert merged.final_metrics is not None
    assert merged.final_metrics.total_prompt_tokens == 7
    assert merged.final_metrics.total_cost_usd == 0.75
    assert merged.final_metrics.total_completion_tokens is None
    assert merged.final_metrics.total_steps == 4


def test_metrics_are_dropped_when_a_turn_has_none():
    merged, _, _ = merge_turns(
        [
            turn(1, "a", [("agent", "x")], metrics={"total_prompt_tokens": 3}),
            turn(2, "b", [("agent", "y")]),
        ],
        "s1",
    )
    assert merged.final_metrics is None


def test_subagent_trajectories_are_concatenated():
    sub = {"schema_version": "ATIF-v1.8", "trajectory_id": "t1", "steps": []}
    sub2 = {**sub, "trajectory_id": "t2"}
    merged, _, _ = merge_turns(
        [
            turn(1, "a", [("agent", "x")], subagents=[sub]),
            turn(2, "b", [("agent", "y")], subagents=[sub2]),
        ],
        "s1",
    )
    assert [t.trajectory_id for t in merged.subagent_trajectories or []] == ["t1", "t2"]


def test_a_turn_without_trajectory_makes_it_partial():
    merged, status, note = merge_turns(
        [
            turn(1, "a", [("agent", "x")]),
            TurnTrajectory(turn=2, run_id="r2", user="b", answer="y", trajectory=None),
        ],
        "s1",
    )
    assert status is TrajectoryStatus.PARTIAL
    assert note == "turn 2 has no trajectory"
    assert [(s.source, s.message) for s in merged.steps][-2:] == [("user", "b"), ("agent", "y")]


def test_merged_document_validates():
    merged, _, _ = merge_turns(
        [turn(1, "a", [("agent", "x")]), turn(2, "b", [("agent", "y")])], "s1"
    )
    assert validate_trajectory(merged.model_dump(mode="json", exclude_none=True)) == merged


T0 = datetime(2026, 1, 1, tzinfo=UTC)


def at(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat()


def session(steps, **extra):
    return Trajectory.model_validate(
        {
            "schema_version": "ATIF-v1.8",
            "session_id": "s",
            "steps": [
                {"step_id": i + 1, "source": source, "message": message, "timestamp": ts}
                for i, (source, message, ts) in enumerate(steps)
            ],
            "final_metrics": {"total_prompt_tokens": 9},
            **extra,
        }
    )


MARKS = [
    TurnMark(started=T0, user="hi"),
    TurnMark(started=T0 + timedelta(seconds=10), user="yes"),
    TurnMark(started=T0 + timedelta(seconds=20), user="yes"),
]


def test_align_inserts_a_turn_s_missing_user_step():
    read = session(
        [
            ("user", "hi", None),
            ("agent", "a1", at(1)),
            ("user", "yes", None),
            ("agent", "a2", at(11)),
            ("agent", "a3", at(21)),
        ]
    )
    aligned = align_turns(read, MARKS)
    assert [(s.step_id, s.source, s.message) for s in aligned.steps] == [
        (1, "user", "hi"),
        (2, "agent", "a1"),
        (3, "user", "yes"),
        (4, "agent", "a2"),
        (5, "user", "yes"),
        (6, "agent", "a3"),
    ]
    assert aligned.final_metrics == read.final_metrics
    assert aligned.extra == {
        "conversation_turns": [
            {"turn": 1, "run_id": None, "first_step_id": 1},
            {"turn": 2, "run_id": None, "first_step_id": 3},
            {"turn": 3, "run_id": None, "first_step_id": 5},
        ]
    }


def test_align_leaves_a_replayed_conversation_as_it_was_read():
    read = session(
        [
            ("system", "sys", None),
            ("user", "hi", None),
            ("agent", "a1", at(1)),
            ("user", "yes", None),
            ("agent", "a2", at(11)),
            ("agent", "tool loop", at(12)),
            ("user", "yes", None),
            ("agent", "a3", at(21)),
        ]
    )
    aligned = align_turns(read, MARKS)
    assert [(s.source, s.message) for s in aligned.steps] == [
        (s.source, s.message) for s in read.steps
    ]
    assert [t["first_step_id"] for t in aligned.extra["conversation_turns"]] == [1, 4, 7]


def test_align_keeps_the_read_extra():
    read = session([("agent", "a1", at(1))], extra={"trajectory_source": "otel"})
    aligned = align_turns(read, MARKS[:1])
    assert aligned.extra is not None
    assert aligned.extra["trajectory_source"] == "otel"
    assert [(s.source, s.message) for s in aligned.steps] == [("user", "hi"), ("agent", "a1")]


def test_align_leaves_a_trajectory_without_timestamps_alone():
    read = session([("agent", "a1", None), ("agent", "a2", None)])
    assert align_turns(read, MARKS) == read


def test_align_treats_a_bad_timestamp_as_none():
    read = session([("agent", "a1", "not a time"), ("agent", "a2", at(11))])
    aligned = align_turns(read, MARKS[:2])
    assert [(s.source, s.message) for s in aligned.steps] == [
        ("user", "hi"),
        ("user", "yes"),
        ("agent", "a1"),
        ("agent", "a2"),
    ]


def test_align_floors_marks_to_the_millisecond():
    late_mark = [
        TurnMark(started=T0, user="hi"),
        TurnMark(started=T0 + timedelta(seconds=10, microseconds=400), user="yes"),
    ]
    read = session([("agent", "a1", at(1)), ("agent", "a2", at(10))])
    aligned = align_turns(read, late_mark)
    assert [t["first_step_id"] for t in aligned.extra["conversation_turns"]] == [1, 3]


NAMED = [
    TurnMark(started=T0, user="hi"),
    TurnMark(started=T0 + timedelta(seconds=10), user="more"),
    TurnMark(started=T0 + timedelta(seconds=20), user="bye"),
]


def turns_of(aligned):
    starts = [t["first_step_id"] for t in aligned.extra["conversation_turns"]]
    ends = [*starts[1:], len(aligned.steps) + 1]
    messages = [s.message for s in aligned.steps]
    return [messages[a - 1 : b - 1] for a, b in zip(starts, ends, strict=True)]


@pytest.mark.parametrize("skew", [-2, -0.5, 0, 2, 9.5])
def test_align_follows_user_messages_when_the_agent_clock_is_off(skew):
    read = session(
        [
            ("user", "hi", None),
            ("agent", "r1", at(1 + skew)),
            ("user", "more", None),
            ("agent", "r2", at(11 + skew)),
            ("user", "bye", None),
            ("agent", "r3", at(21 + skew)),
        ]
    )
    assert turns_of(align_turns(read, NAMED)) == [["hi", "r1"], ["more", "r2"], ["bye", "r3"]]


ANSWERED = [
    mark.model_copy(update={"answer": answer})
    for mark, answer in zip(NAMED, ["r1", "r2", "r3"], strict=True)
]


@pytest.mark.parametrize("skew", [-2, 0, 9.5])
def test_align_follows_the_replies_when_no_user_message_was_recorded(skew):
    read = session(
        [
            ("agent", "r1", at(1 + skew)),
            ("agent", "look up", at(11 + skew)),
            ("agent", " r2\n", at(12 + skew)),
            ("agent", "r3", at(21 + skew)),
        ]
    )
    assert turns_of(align_turns(read, ANSWERED)) == [
        ["hi", "r1"],
        ["more", "look up", " r2\n"],
        ["bye", "r3"],
    ]


def test_align_keeps_work_after_a_reply_in_its_turn():
    read = session(
        [
            ("agent", "r1", at(1)),
            ("agent", "follow-ups", at(3)),
            ("agent", "r2", at(11)),
            ("agent", "r3", at(21)),
        ]
    )
    assert turns_of(align_turns(read, ANSWERED)) == [
        ["hi", "r1", "follow-ups"],
        ["more", "r2"],
        ["bye", "r3"],
    ]


def test_align_lets_a_user_message_end_the_turn_after_its_reply():
    read = session(
        [
            ("user", "hi", None),
            ("agent", "r1", at(-1)),
            ("agent", "follow-ups", at(1)),
            ("user", "more", None),
            ("agent", "r2", at(9)),
        ]
    )
    assert turns_of(align_turns(read, ANSWERED[:2])) == [
        ["hi", "r1", "follow-ups"],
        ["more", "r2"],
    ]


def test_align_matches_the_same_reply_in_several_turns_only_when_each_is_there():
    marks = [mark.model_copy(update={"answer": "ok"}) for mark in NAMED]
    each = session([("agent", "ok", at(-1)), ("agent", "ok", at(9)), ("agent", "ok", at(19))])
    assert turns_of(align_turns(each, marks)) == [["hi", "ok"], ["more", "ok"], ["bye", "ok"]]
    one_missing = session([("agent", "ok", at(11)), ("agent", "ok", at(21))])
    assert turns_of(align_turns(one_missing, marks)) == [["hi"], ["more", "ok"], ["bye", "ok"]]
    last_missing = session([("agent", "ok", at(1)), ("agent", "ok", at(11))])
    assert turns_of(align_turns(last_missing, marks)) == [["hi", "ok"], ["more", "ok"], ["bye"]]


def test_align_uses_timestamps_when_the_reply_was_reworded():
    read = session([("agent", "draft", at(1)), ("agent", "r2", at(11)), ("agent", "r3", at(21))])
    assert turns_of(align_turns(read, ANSWERED)) == [["hi", "draft"], ["more", "r2"], ["bye", "r3"]]


def test_align_matches_repeated_user_messages_in_order():
    read = session(
        [
            ("user", "hi", None),
            ("agent", "r1", at(-1)),
            ("user", "yes", None),
            ("agent", "r2", at(9)),
            ("user", "yes", None),
            ("agent", "r3", at(19)),
        ]
    )
    assert turns_of(align_turns(read, MARKS)) == [["hi", "r1"], ["yes", "r2"], ["yes", "r3"]]


def test_align_does_not_repeat_a_trimmed_user_message():
    marks = [NAMED[0], TurnMark(started=T0 + timedelta(seconds=10), user=" more\n")]
    read = session(
        [("user", "hi", None), ("agent", "r1", at(1)), ("user", "more", None)]
        + [("agent", "r2", at(11))]
    )
    assert turns_of(align_turns(read, marks)) == [["hi", "r1"], ["more", "r2"]]


def test_align_uses_timestamps_when_no_user_message_was_recorded():
    read = session([("agent", "r1", at(1)), ("agent", "r2", at(11)), ("agent", "r3", at(21))])
    assert turns_of(align_turns(read, NAMED)) == [["hi", "r1"], ["more", "r2"], ["bye", "r3"]]


def test_align_ignores_an_agent_s_own_user_message_with_the_same_text():
    read = session(
        [
            ("user", "hi", None),
            ("agent", "r1", at(1)),
            ("user", "more", at(2)),
            ("agent", "r1b", at(3)),
            ("user", "more", at(10)),
            ("agent", "r2", at(11)),
        ]
    )
    assert turns_of(align_turns(read, NAMED[:2])) == [["hi", "r1", "more", "r1b"], ["more", "r2"]]


def timed(steps):
    read = session([("agent", message, at(start)) for message, start, _ in steps])
    ended = [
        step.model_copy(update={"extra": {"ended_at": at(end)}})
        for step, (_, _, end) in zip(read.steps, steps, strict=True)
    ]
    return read.model_copy(update={"steps": ended})


RECEIVED = [
    mark.model_copy(update={"finished": T0 + timedelta(seconds=seconds)})
    for mark, seconds in zip(ANSWERED, [8, 18, 28], strict=True)
]


@pytest.mark.parametrize("skew", [-3600, -8, -1, 0, 3, 3600])
def test_align_corrects_the_agent_s_clock_by_when_its_replies_arrived(skew):
    steps = [
        ("r1", 0.5, 7.9),
        ("saved notes", 8.2, 9),
        ("look up", 10.2, 14),
        ("r2", 14, 17.8),
        ("r3", 20.3, 27.7),
    ]
    read = timed([(message, start + skew, end + skew) for message, start, end in steps])
    aligned = align_turns(read, RECEIVED)
    assert turns_of(aligned) == [
        ["hi", "r1", "saved notes"],
        ["more", "look up", "r2"],
        ["bye", "r3"],
    ]
    assert [s.timestamp for s in aligned.steps if s.source == "agent"] == [
        s.timestamp for s in read.steps
    ]


def test_align_keeps_a_right_clock_when_replies_are_sent_long_after_they_are_written():
    read = timed([("r1", 1, 3), ("saved notes", 6, 7), ("r2", 11, 13), ("r3", 21, 23)])
    assert turns_of(align_turns(read, RECEIVED)) == [
        ["hi", "r1", "saved notes"],
        ["more", "r2"],
        ["bye", "r3"],
    ]


def test_align_keeps_a_right_clock_when_replies_arrive_before_their_span_ends():
    read = timed([("r1", 0.1, 8.5), ("look up", 10.1, 12), ("r2", 12, 18.5), ("r3", 20.1, 28.5)])
    assert turns_of(align_turns(read, RECEIVED)) == [
        ["hi", "r1"],
        ["more", "look up", "r2"],
        ["bye", "r3"],
    ]


def test_align_ignores_a_bad_end_time():
    read = timed([("r1", 1, 3), ("r2", 11, 13), ("r3", 21, 23)])
    first = read.steps[0].model_copy(update={"extra": {"ended_at": "not a time"}})
    read = read.model_copy(update={"steps": [first, *read.steps[1:]]})
    assert turns_of(align_turns(read, RECEIVED)) == [["hi", "r1"], ["more", "r2"], ["bye", "r3"]]
