import asyncio
from datetime import UTC, datetime

import httpx2
import pytest

from evalkit.contracts.atif import TrajectoryValidationError
from evalkit.contracts.harness import (
    ConversationMessage,
    FileRef,
    InputAnswer,
    PendingInput,
    QuestionAnswer,
    RunConversation,
    RunListParams,
    RunMetadata,
)
from evalkit.contracts.settings import AgentSettings
from evalkit.core.harness import (
    KEEPALIVE_EXPIRY_SECONDS,
    MAX_PAUSES,
    AnswerRefused,
    HarnessClient,
    RunTimeout,
)
from evalkit.core.paths import UnsafePathError
from tests.fake_agents import fake_agent
from tests.fake_harness import FakeHarness, pause


def make_client(fake: FakeHarness, **cfg_overrides) -> HarnessClient:
    settings = AgentSettings(
        **{"poll_interval_seconds": 0, "run_timeout_seconds": 1, **cfg_overrides}
    )
    agent = fake_agent(settings=settings)
    return HarnessClient(agent, "client-key", transport=httpx2.ASGITransport(app=fake.app))


async def test_start_poll_completed():
    fake = FakeHarness(answer="hello", complete_after_polls=2)
    client = make_client(fake)
    run_id = await client.start_run(
        {"question": "hi"}, metadata=RunMetadata(experiment_id="e1", case_id="c1", repetition=1)
    )
    status = await client.poll_until_terminal(run_id)
    assert status.status == "completed"
    assert status.answer == "hello"
    assert fake.received_payloads[run_id]["metadata"]["case_id"] == "c1"
    assert fake.stop_calls == []


async def test_multipart_run_with_file():
    fake = FakeHarness()
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"}, files=[("doc.pdf", b"%PDF fake")])
    assert fake.received_files[run_id] == [("doc.pdf", b"%PDF fake")]
    assert fake.received_payloads[run_id]["input"] == {"question": "hi"}


async def test_json_run_with_file_urls():
    fake = FakeHarness(capabilities_overrides={"accepts": {"file_urls": True}})
    client = make_client(fake)
    run_id = await client.start_run(
        {"question": "hi"},
        file_refs=[FileRef(name="a.csv", url="s3://b/fixtures/a.csv", context="Prices.")],
    )
    assert fake.received_file_urls[run_id] == [
        {"name": "a.csv", "url": "s3://b/fixtures/a.csv", "context": "Prices."}
    ]
    assert run_id not in fake.received_files
    assert fake.received_payloads[run_id]["input"] == {"question": "hi"}


async def test_start_run_error_includes_response_body():
    fake = FakeHarness(reject_multipart="Invalid input: expected object, received undefined")
    client = make_client(fake)
    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        await client.start_run({"question": "hi"}, files=[("doc.csv", b"a,b")])
    message = str(exc_info.value)
    assert "400" in message
    assert "POST http://fake/evalkit/v1/runs" in message
    assert "expected object, received undefined" in message


async def test_timeout_calls_stop_when_accepted():
    fake = FakeHarness(complete_after_polls=10_000)
    client = make_client(fake, run_timeout_seconds=0)
    run_id = await client.start_run({"question": "hi"})
    with pytest.raises(RunTimeout):
        await client.poll_until_terminal(run_id)
    assert fake.stop_calls == [run_id]


async def test_timeout_waits_for_terminal_after_stop():
    fake = FakeHarness(complete_after_polls=10_000, stop_settles_after_polls=3)
    client = make_client(fake, run_timeout_seconds=0, stop_grace_seconds=5)
    run_id = await client.start_run({"question": "hi"})
    with pytest.raises(RunTimeout) as exc_info:
        await client.poll_until_terminal(run_id)
    assert exc_info.value.last_status.status == "cancelled"
    assert fake.runs[run_id]["polls_after_stop"] == 4


async def test_post_stop_wait_is_capped():
    fake = FakeHarness(complete_after_polls=10_000, stop_settles_after_polls=10_000)
    client = make_client(fake, run_timeout_seconds=0, stop_grace_seconds=0)
    run_id = await client.start_run({"question": "hi"})
    with pytest.raises(RunTimeout):
        await client.poll_until_terminal(run_id)
    assert fake.runs[run_id]["polls_after_stop"] == 0


async def test_timeout_never_stops_when_not_accepted():
    fake = FakeHarness(
        complete_after_polls=10_000, capabilities_overrides={"accepts": {"stop": False}}
    )
    client = make_client(fake, run_timeout_seconds=0)
    run_id = await client.start_run({"question": "hi"})
    with pytest.raises(RunTimeout):
        await client.poll_until_terminal(run_id)
    assert fake.stop_calls == []


async def test_trajectory_validation_error_surfaces():
    fake = FakeHarness(trajectory_doc={"schema_version": "bogus", "steps": []})
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    with pytest.raises(TrajectoryValidationError):
        await client.trajectory(run_id)


async def test_trajectory_valid():
    fake = FakeHarness()
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    doc = await client.trajectory(run_id)
    assert doc.agent.name == "myagent"


async def test_bearer_enforced():
    fake = FakeHarness(api_key="other-key")
    client = make_client(fake)
    with pytest.raises(httpx2.HTTPStatusError) as err:
        await client.capabilities()
    assert err.value.response.status_code == 401


async def test_list_runs_and_files():
    fake = FakeHarness(workspace_files={"outputs/report.md": b"# report"})
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    runs = await client.list_runs()
    assert runs.total == 1 and runs.runs[0].run_id == run_id
    files = await client.list_files(run_id)
    assert files.files[0].path == "outputs/report.md"
    assert await client.get_file(run_id, "outputs/report.md") == b"# report"


async def test_stream_file_yields_the_body_and_raises_before_yielding():
    big = bytes(range(256)) * 8192
    fake = FakeHarness(workspace_files={"out/big.bin": big})
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    file = await client.stream_file(run_id, "out/big.bin")
    assert file.size == len(big)
    assert b"".join([chunk async for chunk in file.chunks]) == big
    with pytest.raises(httpx2.HTTPStatusError) as exc:
        await client.stream_file(run_id, "missing.bin")
    assert exc.value.response.status_code == 404
    with pytest.raises(UnsafePathError):
        await client.stream_file(run_id, "../etc/passwd")
    await client.aclose()


async def test_list_runs_passes_time_window():
    fake = FakeHarness()
    client = make_client(fake)
    await client.start_run({"question": "hi"})
    after = await client.list_runs(RunListParams(since=datetime(2026, 9, 2, tzinfo=UTC)))
    before = await client.list_runs(RunListParams(until=datetime(2026, 9, 2, tzinfo=UTC)))
    assert after.runs == [] and len(before.runs) == 1


def test_run_list_params_serialises_times_as_utc_iso():
    query = RunListParams(since=datetime(2026, 10, 1, tzinfo=UTC)).as_query()
    assert query["since"] == "2026-10-01T00:00:00Z" and "until" not in query


async def test_multipart_payload_carries_file_context():
    fake = FakeHarness()
    client = make_client(fake)
    run_id = await client.start_run(
        {"question": "hi"},
        files=[("a.csv", b"x,y")],
        file_refs=[FileRef(name="a.csv", context="Prices.")],
    )
    assert fake.received_files[run_id] == [("a.csv", b"x,y")]
    assert fake.received_payloads[run_id]["files"] == [{"name": "a.csv", "context": "Prices."}]


STALE_CONNECTION_ERRORS = [
    httpx2.RemoteProtocolError("Server disconnected without sending a response."),
    httpx2.ReadError(""),
]


class DisconnectingTransport(httpx2.AsyncBaseTransport):
    def __init__(
        self,
        inner: httpx2.AsyncBaseTransport,
        drops: int,
        error: httpx2.TransportError,
        method: str = "GET",
    ):
        self.inner = inner
        self.drops = drops
        self.error = error
        self.method = method
        self.dropped = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == self.method and self.dropped < self.drops:
            self.dropped += 1
            raise type(self.error)(str(self.error), request=request)
        return await self.inner.handle_async_request(request)


def make_disconnecting_client(
    fake: FakeHarness, drops: int, error: httpx2.TransportError, method: str = "GET"
) -> tuple[HarnessClient, DisconnectingTransport]:
    transport = DisconnectingTransport(httpx2.ASGITransport(app=fake.app), drops, error, method)
    agent = fake_agent(settings=AgentSettings(poll_interval_seconds=0, run_timeout_seconds=1))
    return HarnessClient(agent, "client-key", transport=transport), transport


@pytest.mark.parametrize("error", STALE_CONNECTION_ERRORS, ids=type)
async def test_get_retries_after_server_disconnect(error):
    fake = FakeHarness(answer="hello")
    client, transport = make_disconnecting_client(fake, drops=2, error=error)
    run_id = await client.start_run({"question": "hi"})
    status = await client.poll_until_terminal(run_id)
    assert status.answer == "hello"
    assert transport.dropped == 2


@pytest.mark.parametrize("error", STALE_CONNECTION_ERRORS, ids=type)
async def test_stream_file_retries_after_server_disconnect(error):
    fake = FakeHarness(workspace_files={"out/a.txt": b"hello"})
    client, transport = make_disconnecting_client(fake, drops=0, error=error)
    run_id = await client.start_run({"question": "hi"})
    transport.drops = 2
    file = await client.stream_file(run_id, "out/a.txt")
    assert b"".join([chunk async for chunk in file.chunks]) == b"hello"
    assert transport.dropped == 2
    await client.aclose()


@pytest.mark.parametrize("error", STALE_CONNECTION_ERRORS, ids=type)
async def test_get_gives_up_after_repeated_disconnects(error):
    fake = FakeHarness()
    client, _ = make_disconnecting_client(fake, drops=10, error=error)
    run_id = await client.start_run({"question": "hi"})
    with pytest.raises(type(error)):
        await client.status(run_id)


@pytest.mark.parametrize("error", STALE_CONNECTION_ERRORS, ids=type)
async def test_post_is_not_retried_after_server_disconnect(error):
    fake = FakeHarness()
    client, transport = make_disconnecting_client(fake, drops=1, error=error, method="POST")
    with pytest.raises(type(error)):
        await client.start_run({"question": "hi"})
    assert transport.dropped == 1
    assert fake.runs == {}


async def test_idle_connections_expire_before_common_server_keepalives():
    client = HarnessClient(fake_agent(), "client-key")
    pool = client._client._transport._pool
    assert pool._keepalive_expiry == KEEPALIVE_EXPIRY_SECONDS
    await client.aclose()


async def test_file_urls_percent_encode_the_run_id_and_each_segment():
    seen: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.raw_path)
        return httpx2.Response(200, content=b"ok")

    client = HarnessClient(fake_agent(), "client-key", transport=httpx2.MockTransport(handler))
    assert await client.get_file("r 1?x", "out dir/a#b.md") == b"ok"
    assert seen == [b"/evalkit/v1/runs/r%201%3Fx/files/out%20dir/a%23b.md"]


@pytest.mark.parametrize(
    ("run_id", "path"),
    [
        ("r", "../internal"),
        ("r", "a/../../x"),
        ("r", "/../etc/passwd"),
        ("r", "a//b"),
        ("..", "a"),
        ("a/b", "c"),
    ],
)
async def test_file_requests_refuse_unsafe_paths(run_id, path):
    client = HarnessClient(
        fake_agent(), "client-key", transport=httpx2.MockTransport(lambda r: httpx2.Response(200))
    )
    with pytest.raises(UnsafePathError):
        await client.get_file(run_id, path)


async def test_create_run_sends_conversation_and_returns_session():
    fake = FakeHarness(conversation="stateful")
    client = make_client(fake)
    first = await client.create_run(
        {"question": "hi"},
        metadata=RunMetadata(case_id="c1", turn=1),
        conversation=RunConversation(messages=[ConversationMessage(role="user", content="hi")]),
    )
    assert first.session_id is not None
    sent = fake.received_payloads[first.run_id]
    assert sent["conversation"] == {"messages": [{"role": "user", "content": "hi"}]}
    assert sent["metadata"]["turn"] == 1
    second = await client.create_run(
        {"question": "hi"},
        conversation=RunConversation(
            session_id=first.session_id,
            messages=[
                ConversationMessage(role="user", content="hi"),
                ConversationMessage(role="assistant", content="reply 1: hi"),
                ConversationMessage(role="user", content="more"),
            ],
        ),
    )
    assert second.session_id == first.session_id
    assert second.run_id != first.run_id
    status = await client.poll_until_terminal(second.run_id)
    assert status.answer == "reply 2: more"


async def test_start_run_still_returns_run_id():
    fake = FakeHarness()
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    assert run_id in fake.received_payloads
    assert "conversation" not in fake.received_payloads[run_id]


async def test_poll_until_terminal_takes_a_shorter_timeout():
    fake = FakeHarness(complete_after_polls=10_000)
    client = make_client(fake, run_timeout_seconds=60, stop_grace_seconds=0)
    run_id = await client.start_run({"question": "hi"})
    with pytest.raises(RunTimeout):
        await client.poll_until_terminal(run_id, timeout_seconds=0)
    assert fake.stop_calls == [run_id]


async def test_poll_until_terminal_polls_once_with_a_spent_budget():
    fake = FakeHarness()
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    status = await client.poll_until_terminal(run_id, timeout_seconds=0)
    assert status.status == "completed"
    assert fake.stop_calls == []


async def test_start_run_accepts_a_numeric_run_id():
    async def numeric(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"run_id": 42})

    agent = fake_agent(settings=AgentSettings(poll_interval_seconds=0))
    client = HarnessClient(agent, "k", transport=httpx2.MockTransport(numeric))
    assert await client.start_run({"question": "hi"}) == "42"


class PicksFirst:
    def __init__(self, delay: float = 0) -> None:
        self.asked: list[str] = []
        self.delay = delay

    async def __call__(self, pending: PendingInput) -> InputAnswer:
        self.asked.append(pending.id)
        await asyncio.sleep(self.delay)
        return InputAnswer(
            id=pending.id,
            answers=[
                QuestionAnswer(question_id=q.id, selected=[q.options[0].label])
                for q in pending.questions
            ],
        )


class LostAnswer(httpx2.AsyncBaseTransport):
    """Loses the first POST of an answer, before or after the agent got it."""

    def __init__(self, inner: httpx2.AsyncBaseTransport, *, delivered: bool) -> None:
        self.inner = inner
        self.delivered = delivered
        self.lost = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if not request.url.path.endswith("/answer") or self.lost:
            return await self.inner.handle_async_request(request)
        self.lost += 1
        if self.delivered:
            await self.inner.handle_async_request(request)
        raise httpx2.ReadError("", request=request)


async def start_pausing(client: HarnessClient) -> str:
    created = await client.create_run({"question": "hi"}, user_input=True)
    return created.run_id


async def test_create_run_sends_user_input_only_when_set():
    fake = FakeHarness()
    client = make_client(fake)
    asked = await start_pausing(client)
    plain = await client.start_run({"question": "hi"})
    assert fake.received_payloads[asked] == {"input": {"question": "hi"}, "user_input": True}
    assert fake.received_payloads[plain] == {"input": {"question": "hi"}}


async def test_two_pauses_are_answered_inside_one_run():
    fake = FakeHarness(answer="done", pauses=[pause("p1", "EU", "US"), pause("p2", "Yes", "No")])
    client = make_client(fake)
    run_id = await start_pausing(client)
    answer = PicksFirst()
    status = await client.poll_until_terminal(run_id, answer=answer)
    assert (status.status, status.answer) == ("completed", "done")
    assert answer.asked == ["p1", "p2"]
    assert fake.received_answers[run_id] == [
        {"id": "p1", "answers": [{"question_id": "q1", "selected": ["EU"]}]},
        {"id": "p2", "answers": [{"question_id": "q1", "selected": ["Yes"]}]},
    ]
    assert list(fake.runs) == [run_id]


@pytest.mark.parametrize("delivered", [False, True])
async def test_a_lost_answer_is_sent_again_without_asking_again(delivered):
    fake = FakeHarness(pauses=[pause("p1", "EU")])
    http = LostAnswer(httpx2.ASGITransport(app=fake.app), delivered=delivered)
    agent = fake_agent(settings=AgentSettings(poll_interval_seconds=0, run_timeout_seconds=5))
    client = HarnessClient(agent, "client-key", transport=http)
    run_id = await start_pausing(client)
    answer = PicksFirst()
    status = await client.poll_until_terminal(run_id, answer=answer)
    assert status.status == "completed"
    assert http.lost == 1
    assert answer.asked == ["p1"]
    assert len(fake.received_answers[run_id]) == 1


async def test_an_agent_that_pauses_too_often_fails_and_is_stopped():
    fake = FakeHarness(pauses=[pause(f"p{n}", "EU") for n in range(MAX_PAUSES + 1)])
    client = make_client(fake, run_timeout_seconds=5)
    run_id = await start_pausing(client)
    answer = PicksFirst()
    status = await client.poll_until_terminal(run_id, answer=answer)
    assert status.status == "failed"
    assert status.error == f"the agent asked its user more than {MAX_PAUSES} times in one run"
    assert len(answer.asked) == MAX_PAUSES
    assert fake.stop_calls == [run_id]


async def test_the_most_pauses_allowed_still_complete():
    fake = FakeHarness(pauses=[pause(f"p{n}", "EU") for n in range(MAX_PAUSES)])
    client = make_client(fake, run_timeout_seconds=5)
    run_id = await start_pausing(client)
    assert (await client.poll_until_terminal(run_id, answer=PicksFirst())).status == "completed"


async def test_the_deadline_cuts_off_an_answer_still_being_written():
    fake = FakeHarness(pauses=[pause("p1", "EU")])
    client = make_client(fake)
    run_id = await start_pausing(client)
    with pytest.raises(RunTimeout) as exc_info:
        await client.poll_until_terminal(run_id, timeout_seconds=0.2, answer=PicksFirst(delay=60))
    assert exc_info.value.last_status.status == "cancelled"
    assert fake.stop_calls == [run_id]
    assert fake.received_answers == {}


async def test_a_timeout_inside_the_answer_is_not_the_runs_timeout():
    async def times_out(pending: PendingInput) -> InputAnswer:
        raise TimeoutError("the model took too long")

    client = make_client(FakeHarness(pauses=[pause("p1", "EU")]))
    run_id = await start_pausing(client)
    with pytest.raises(TimeoutError, match="the model took too long"):
        await client.poll_until_terminal(run_id, answer=times_out)


async def test_a_pause_nobody_can_answer_fails_and_is_stopped():
    fake = FakeHarness(pauses=[pause("p1", "EU")], pause_unasked=True)
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    status = await client.poll_until_terminal(run_id)
    assert status.status == "failed"
    assert status.error == (
        "the agent asked its user a question, but this run was not started with user_input, "
        "so nobody can answer"
    )
    assert fake.stop_calls == [run_id]


async def test_an_agent_that_refuses_the_answer_raises_its_own_error():
    fake = FakeHarness(pauses=[pause("p1", "EU")], answer_status=500)
    client = make_client(fake)
    run_id = await start_pausing(client)
    with pytest.raises(AnswerRefused, match=r"harness returned 500 for POST .*/answer"):
        await client.poll_until_terminal(run_id, answer=PicksFirst())


async def test_cleanup_names_the_run():
    fake = FakeHarness()
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    await client.cleanup(run_id)
    assert fake.cleanup_calls == [run_id]


async def test_cleanup_waits_for_a_run_that_is_still_stopping():
    fake = FakeHarness(busy_cleanups=2)
    client = make_client(fake)
    run_id = await client.start_run({"question": "hi"})
    await client.cleanup(run_id)
    assert fake.cleanup_calls == [run_id] * 3


@pytest.mark.parametrize(("status", "grace"), [(500, 5), (409, 0)])
async def test_a_refused_cleanup_raises(status, grace):
    fake = FakeHarness(cleanup_status=status)
    client = make_client(fake, stop_grace_seconds=grace)
    run_id = await client.start_run({"question": "hi"})
    with pytest.raises(httpx2.HTTPStatusError, match="cleanup refused"):
        await client.cleanup(run_id)
    assert fake.cleanup_calls == [run_id]
