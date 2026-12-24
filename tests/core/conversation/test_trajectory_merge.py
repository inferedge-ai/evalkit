import tracemalloc
from datetime import UTC, datetime, timedelta

import pytest

from evalkit.contracts.atif import Trajectory, validate_trajectory
from evalkit.contracts.enums import TrajectoryStatus
from evalkit.core.conversation.trajectory_merge import (
    TurnMark,
    TurnTrajectory,
    align_turns,
    check_session_trajectory,
    from_messages,
    merge_turns,
    messages_only,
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


def test_align_places_nothing_when_no_message_can_be_found():
    aligned = align_turns(session([("agent", "x", None), ("agent", "y", None)]), SAID)
    assert [(s.source, s.message) for s in aligned.steps] == [
        ("user", "hi"),
        ("agent", "a1"),
        ("user", "more"),
        ("agent", "a2"),
        ("agent", "x"),
        ("agent", "y"),
    ]
    assert placed(aligned) == ([1, 3], [5, 6])
    assert aligned.extra["conversation_missing_turns"] == [1, 2]
    assert not messages_only(aligned)


SAID = [
    TurnMark(started=T0, user="hi", answer="a1"),
    TurnMark(started=T0 + timedelta(seconds=10), user="more", answer="a2"),
]


def untimed(*steps):
    return session([(source, message, None) for source, message in steps])


def placed(trajectory):
    firsts = [t["first_step_id"] for t in trajectory.extra["conversation_turns"]]
    return firsts, trajectory.extra.get("conversation_unassigned_step_ids")


def test_align_without_timestamps_ignores_a_user_step_the_agent_added():
    read = untimed(
        ("user", "hi"),
        ("agent", "looking"),
        ("user", "<reminder> stay brief"),
        ("agent", "a1"),
        ("user", "more"),
        ("agent", "a2"),
    )
    aligned = align_turns(read, SAID)
    assert [s.message for s in aligned.steps] == [s.message for s in read.steps]
    assert placed(aligned) == ([1, 5], None)


def test_align_without_timestamps_uses_replies_when_a_message_is_missing():
    read = untimed(("user", "hi"), ("agent", "a1"), ("agent", "tool loop"), ("agent", "a2"))
    aligned = align_turns(read, SAID)
    assert [s.message for s in aligned.steps] == ["hi", "a1", "more", "tool loop", "a2"]
    assert placed(aligned) == ([1, 3], None)


def test_align_without_timestamps_counts_user_steps_the_agent_reworded():
    marks = [mark.model_copy(update={"answer": None}) for mark in SAID]
    read = untimed(("user", "Q: hi"), ("agent", "x"), ("user", "Q: more"), ("agent", "y"))
    aligned = align_turns(read, marks)
    assert placed(aligned)[1] is None
    second = aligned.steps[placed(aligned)[0][1] - 1 :]
    assert [s.message for s in second if s.source == "agent"] == ["y"]


def test_align_without_timestamps_does_not_guess_from_a_wrong_count():
    marks = [mark.model_copy(update={"answer": None}) for mark in SAID]
    read = untimed(("user", "Q: hi"), ("user", "note"), ("agent", "x"), ("user", "Q: more"))
    aligned = align_turns(read, marks)
    assert [s.message for s in aligned.steps] == ["hi", "more", "Q: hi", "note", "x", "Q: more"]
    assert placed(aligned) == ([1, 2], [3, 4, 5, 6])


def test_align_leaves_earlier_messages_of_the_session_before_the_first_turn():
    read = untimed(
        ("user", "earlier"),
        ("agent", "before"),
        ("user", "hi"),
        ("agent", "a1"),
        ("user", "more"),
        ("agent", "a2"),
    )
    assert placed(align_turns(read, SAID)) == ([3, 5], None)


def test_align_marks_a_turn_with_no_steps_as_missing_and_keeps_its_reply():
    aligned = align_turns(untimed(("user", "hi"), ("agent", "a1")), SAID)
    assert [(s.source, s.message) for s in aligned.steps] == [
        ("user", "hi"),
        ("agent", "a1"),
        ("user", "more"),
        ("agent", "a2"),
    ]
    assert aligned.extra["conversation_missing_turns"] == [2]


def test_align_marks_turns_without_steps_as_missing_when_a_step_has_no_turn():
    marks = [*MARKS[:2], TurnMark(started=T0 + timedelta(seconds=20), user="end", answer="a3")]
    read = session([("agent", "unsure", None), ("agent", "a3", at(21))])
    aligned = align_turns(read, marks)
    assert aligned.extra["conversation_unassigned_step_ids"] == [5]
    assert aligned.extra["conversation_missing_turns"] == [1, 2]


def test_align_treats_a_bad_timestamp_as_none():
    read = session([("agent", "a1", "not a time"), ("agent", "a2", at(11))])
    aligned = align_turns(read, MARKS[:2])
    assert [(s.step_id, s.source, s.message) for s in aligned.steps] == [
        (1, "user", "hi"),
        (2, "user", "yes"),
        (3, "agent", "a2"),
        (4, "agent", "a1"),
    ]
    assert aligned.extra["conversation_unassigned_step_ids"] == [4]


def test_align_places_an_unstamped_step_only_between_steps_of_one_turn():
    read = session(
        [
            ("agent", "a1", at(1)),
            ("agent", "between", None),
            ("agent", "a1b", at(2)),
            ("agent", "unsure", None),
            ("agent", "a2", at(11)),
            ("agent", "after the last", None),
        ]
    )
    aligned = align_turns(read, MARKS[:2])
    assert [(s.step_id, s.message) for s in aligned.steps] == [
        (1, "hi"),
        (2, "a1"),
        (3, "between"),
        (4, "a1b"),
        (5, "yes"),
        (6, "a2"),
        (7, "after the last"),
        (8, "unsure"),
    ]
    assert aligned.extra["conversation_turns"] == [
        {"turn": 1, "run_id": None, "first_step_id": 1},
        {"turn": 2, "run_id": None, "first_step_id": 5},
    ]
    assert aligned.extra["conversation_unassigned_step_ids"] == [8]


def test_align_records_no_unassigned_ids_when_every_step_is_placed():
    read = session([("user", "hi", None), ("agent", "a1", at(1))])
    aligned = align_turns(read, MARKS[:1])
    assert "conversation_unassigned_step_ids" not in (aligned.extra or {})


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
    aligned = align_turns(one_missing, marks)
    assert turns_of(aligned) == [["hi", "ok"], ["more", "ok"], ["bye", "ok"]]
    assert aligned.extra["conversation_missing_turns"] == [1]
    last_missing = session([("agent", "ok", at(1)), ("agent", "ok", at(11))])
    aligned = align_turns(last_missing, marks)
    assert turns_of(aligned) == [["hi", "ok"], ["more", "ok"], ["bye", "ok"]]
    assert aligned.extra["conversation_missing_turns"] == [3]


def test_align_uses_timestamps_when_the_reply_was_reworded():
    read = session([("agent", "draft", at(1)), ("agent", "r2", at(11)), ("agent", "r3", at(21))])
    assert turns_of(align_turns(read, ANSWERED)) == [
        ["hi", "draft", "r1"],
        ["more", "r2"],
        ["bye", "r3"],
    ]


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


def sub(trajectory_id, message):
    return {
        "schema_version": "ATIF-v1.8",
        "trajectory_id": trajectory_id,
        "steps": [{"step_id": 1, "source": "agent", "message": message}],
    }


def delegating(trajectory_id):
    return {
        "step_id": 1,
        "source": "agent",
        "message": "delegating",
        "observation": {
            "results": [{"subagent_trajectory_ref": [{"trajectory_id": trajectory_id}]}]
        },
    }


def turn_with_subagent(n, user, trajectory_id, message):
    trajectory = Trajectory.model_validate(
        {
            "schema_version": "ATIF-v1.8",
            "steps": [delegating(trajectory_id)],
            "subagent_trajectories": [sub(trajectory_id, message)],
        }
    )
    return TurnTrajectory(turn=n, run_id=f"r{n}", user=user, answer=None, trajectory=trajectory)


def test_subagent_trajectories_concatenate_and_clashing_ids_are_suffixed():
    merged, _, _ = merge_turns(
        [
            turn_with_subagent(1, "a", "sub-1", "first"),
            turn_with_subagent(2, "b", "sub-1", "second"),
            turn_with_subagent(3, "c", "sub-2", "third"),
        ],
        "s",
    )
    subagents = merged.subagent_trajectories or []
    assert [(s.trajectory_id, s.steps[0].message) for s in subagents] == [
        ("sub-1", "first"),
        ("sub-1-turn2", "second"),
        ("sub-2", "third"),
    ]
    refs = [
        ref.trajectory_id
        for step in merged.steps
        if step.observation is not None
        for result in step.observation.results
        for ref in result.subagent_trajectory_ref or []
    ]
    assert refs == ["sub-1", "sub-1-turn2", "sub-2"]


def test_merge_records_the_turn_of_each_subagent_trajectory():
    unnamed = {"schema_version": "ATIF-v1.8", "steps": []}
    merged, _, _ = merge_turns(
        [
            turn_with_subagent(1, "a", "sub-1", "first"),
            turn_with_subagent(2, "b", "sub-1", "second"),
            turn(3, "c", [("agent", "x")], subagents=[unnamed]),
        ],
        "s",
    )
    assert merged.extra is not None
    assert merged.extra["conversation_subagent_turns"] == {
        "sub-1": 1,
        "sub-1-turn2": 2,
        "subagent_trajectories[2]": 3,
    }


def test_merge_drops_turn_keys_a_turn_s_own_extra_carried():
    stale = {"conversation_subagent_turns": {"x": 9}, "conversation_unassigned_step_ids": [3]}
    first = turn(1, "hi", [("agent", "hello")])
    assert first.trajectory is not None
    first = first.model_copy(
        update={"trajectory": first.trajectory.model_copy(update={"extra": stale})}
    )
    merged, _, _ = merge_turns([first], "s")
    assert merged.extra == {"conversation_turns": [{"turn": 1, "run_id": "r1", "first_step_id": 1}]}


def test_merge_without_subagents_records_no_subagent_turns():
    merged, _, _ = merge_turns([turn(1, "hi", [("agent", "hello")])], "s")
    assert "conversation_subagent_turns" not in (merged.extra or {})


def test_a_missing_turn_is_filled_and_marked_partial():
    missing = TurnTrajectory(turn=2, run_id="r2", user="more", answer="ok", trajectory=None)
    merged, status, note = merge_turns([turn(1, "hi", [("agent", "hello")]), missing], "s")
    assert [(s.source, s.message) for s in merged.steps][-2:] == [("user", "more"), ("agent", "ok")]
    assert status == TrajectoryStatus.PARTIAL
    assert note == "turn 2 has no trajectory"
    assert merged.extra["conversation_missing_turns"] == [2]
    complete, _, _ = merge_turns([turn(1, "hi", [("agent", "hello")])], "s")
    assert "conversation_missing_turns" not in complete.extra


def test_session_trajectory_with_fewer_user_steps_than_turns_gets_a_note():
    whole = traj([("user", "a"), ("agent", "x"), ("user", "b"), ("agent", "y")])
    assert check_session_trajectory(whole, align_turns(whole, SAID), 2) is None
    assert check_session_trajectory(whole, align_turns(whole, SAID), 3) == (
        "the session trajectory holds 2 user messages for 3 turns"
    )


def test_session_trajectory_without_a_turn_s_reply_gets_a_note():
    compacted = traj([("user", "summary"), ("user", "hi"), ("agent", "a1")])
    aligned = align_turns(compacted, SAID)
    assert check_session_trajectory(compacted, aligned, 1) is None
    assert check_session_trajectory(compacted, aligned, 2) == (
        "the session trajectory has no agent step for turn 2"
    )


def test_a_renamed_subagent_id_never_takes_a_real_one():
    two = Trajectory.model_validate(
        {
            "schema_version": "ATIF-v1.8",
            "steps": [delegating("sub-1"), {**delegating("sub-1-turn2"), "step_id": 2}],
            "subagent_trajectories": [sub("sub-1", "again"), sub("sub-1-turn2", "real")],
        }
    )
    later = TurnTrajectory(turn=2, run_id="r2", user="b", answer=None, trajectory=two)
    first = turn_with_subagent(1, "a", "sub-1", "first")
    merged, _, _ = merge_turns([first, later], "s")
    ids = [s.trajectory_id for s in merged.subagent_trajectories or []]
    assert ids == ["sub-1", "sub-1-turn2-2", "sub-1-turn2"]
    assert later.trajectory is not None
    assert [s.trajectory_id for s in later.trajectory.subagent_trajectories or []] == [
        "sub-1",
        "sub-1-turn2",
    ]


def test_a_conversation_without_a_trajectory_keeps_its_messages():
    document = from_messages(SAID, "s1")
    assert [(s.source, s.message) for s in document.steps] == [
        ("user", "hi"),
        ("agent", "a1"),
        ("user", "more"),
        ("agent", "a2"),
    ]
    assert document.session_id == "s1"
    assert document.extra["conversation_missing_turns"] == [1, 2]
    assert messages_only(document)
    assert not messages_only(align_turns(untimed(("user", "hi"), ("agent", "a1")), SAID))


@pytest.mark.parametrize(
    ("texts", "answer", "kept"),
    [
        (("Checking...", "Done."), "Checking...\n\nDone.", ("Checking...", "Done.")),
        (("thinking aloud",), "hello", ("thinking aloud", "hello")),
        (("OK, running",), "OK", ("OK, running", "OK")),
        (("done",), " ", ("done",)),
    ],
)
def test_a_reply_the_steps_do_not_hold_is_added(texts, answer, kept):
    steps = traj([("user", "go"), *(("agent", text) for text in texts)])
    given = TurnTrajectory(turn=1, run_id="r1", user="go", answer=answer, trajectory=steps)
    merged, _, _ = merge_turns([given], "s1")
    assert tuple(s.message for s in merged.steps) == ("go", *kept)


def test_a_reply_is_looked_for_in_a_long_turn_without_joining_every_run():
    texts = [f"{i:03d} " + "x" * 996 for i in range(300)]
    steps = traj([("user", "go"), *(("agent", text) for text in texts)])
    answer = f"{texts[-2]}\n\n{texts[-1]}"
    given = TurnTrajectory(turn=1, run_id="r1", user="go", answer=answer, trajectory=steps)
    tracemalloc.start()
    try:
        merged, _, _ = merge_turns([given], "s1")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(merged.steps) == 301
    assert peak < 20_000_000
