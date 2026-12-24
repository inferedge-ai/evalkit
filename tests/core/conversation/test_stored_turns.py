from datetime import UTC, datetime, timedelta

from evalkit.contracts.enums import RunStatus, TrajectoryStatus
from evalkit.core.agent_runs import store_trajectory
from evalkit.core.conversation.record import MAX_MESSAGE_CHARS
from evalkit.core.conversation.stored_turns import stored_marks
from evalkit.core.conversation.trajectory_merge import TurnMark, from_messages
from evalkit.core.scoring import build_context
from evalkit.store.base import AgentRunRecord
from tests.fake_agents import fake_agent
from tests.fake_blob import DictBlobStore

START = datetime(2026, 1, 1, tzinfo=UTC)
MARKS = [
    TurnMark(started=START, user="hi", answer="hello"),
    TurnMark(started=START + timedelta(seconds=10), user="and now?", answer="done"),
]


def record(**changes) -> dict:
    return {
        "turns": 2,
        "max_turns": 2,
        "ended_by": "script_end",
        "mode": "scripted",
        "user_messages": ["hi", "and now?"],
        "turn_started_at": [mark.started.isoformat() for mark in MARKS],
        "turn_wall_ms": [1000, 2000],
        **changes,
    }


def agent_run(**changes) -> AgentRunRecord:
    return AgentRunRecord(
        harness_run_id="run-1",
        status=RunStatus.COMPLETED,
        answer="done",
        started_at=START,
        trajectory_status=TrajectoryStatus.UNAVAILABLE,
    ).model_copy(update=changes)


def test_the_turns_of_a_stored_run_have_their_messages_replies_and_times():
    stored = from_messages(MARKS, "s-1").model_dump(exclude_none=True)

    marks = stored_marks(record(), stored, agent_run())

    assert marks is not None
    assert [(m.started, m.user, m.answer) for m in marks] == [
        (m.started, m.user, m.answer) for m in MARKS
    ]
    assert marks[1].finished == START + timedelta(seconds=12, milliseconds=1)


def test_a_message_the_record_cut_is_read_in_full_from_the_stored_document():
    long = "x" * (MAX_MESSAGE_CHARS + 5)
    sent = [MARKS[0].model_copy(update={"user": long}), MARKS[1]]
    stored = from_messages(sent, "s-1").model_dump(exclude_none=True)
    cut = record(user_messages=[long[:MAX_MESSAGE_CHARS], "and now?"], truncated=True)

    marks = stored_marks(cut, stored, agent_run())

    assert marks is not None
    assert [mark.user for mark in marks] == [long, "and now?"]


def test_without_a_stored_document_only_the_last_reply_is_known():
    marks = stored_marks(record(), None, agent_run())

    assert marks is not None
    assert [mark.answer for mark in marks] == [None, "done"]


def test_a_run_that_did_not_record_turn_times_has_no_marks():
    assert stored_marks(record(turn_started_at=None), None, agent_run()) is None
    assert stored_marks(record(turn_wall_ms=None), None, agent_run()) is None


async def test_a_run_with_only_its_messages_stored_is_scored_without_a_trajectory():
    blob = DictBlobStore()
    agent = fake_agent()
    key = await store_trajectory(
        blob, {}, agent.id, "run-1", from_messages(MARKS, "s-1"), TrajectoryStatus.UNAVAILABLE, None
    )

    ctx, view = await build_context(
        blob, agent, {}, agent_run(trajectory_key=key), conversation=record()
    )

    assert view is None and ctx.trajectory_view is None
    assert ctx.turn_view is not None
    assert [turn.shown for turn in ctx.turn_view.turns] == [("hello",), ("done",)]
