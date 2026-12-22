import httpx2

from tests.fake_harness import FakeHarness, conversation_trajectory

HEADERS = {"x-api-key": "client-key"}


def http(fake: FakeHarness) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=fake.app), base_url="http://fake", headers=HEADERS
    )


def turn(messages: list[str], session_id: str | None = None) -> dict:
    roles = ["user", "assistant"]
    return {
        "input": {"question": messages[0]},
        "conversation": {
            "session_id": session_id,
            "messages": [{"role": roles[i % 2], "content": m} for i, m in enumerate(messages)],
        },
    }


async def test_stateful_fake_serves_the_session_trajectory():
    fake = FakeHarness(conversation="stateful", end_after_turns=2)
    assert fake.capabilities["accepts"]["conversation"] is True
    assert fake.capabilities["provides"]["session_trajectory"] is True
    async with http(fake) as client:
        first = (await client.post("/evalkit/v1/runs", json=turn(["hi"]))).json()
        assert first == {"run_id": "sess-1", "session_id": "conv-1"}
        body = turn(["hi", "reply 1: hi", "more"], session_id="conv-1")
        second = (await client.post("/evalkit/v1/runs", json=body)).json()
        assert second == {"run_id": "sess-2", "session_id": "conv-1"}
        status = (await client.get("/evalkit/v1/runs/sess-2")).json()
        assert status["answer"] == "reply 2: more"
        assert status["conversation_ended"] is True
        trajectory = (await client.get("/evalkit/v1/runs/sess-2/trajectory")).json()
    assert trajectory == conversation_trajectory(
        [("hi", "reply 1: hi"), ("more", "reply 2: more")], "conv-1"
    )


async def test_stateless_fake_serves_one_turn_and_can_misbehave():
    fake = FakeHarness(
        conversation="stateless", reuse_run_id_on_turn=2, omit_session_id=True, fail_on_turn=2
    )
    assert fake.capabilities["provides"]["session_trajectory"] is False
    async with http(fake) as client:
        assert (await client.post("/evalkit/v1/runs", json=turn(["hi"]))).json() == {
            "run_id": "sess-1"
        }
        body = turn(["hi", "reply 1: hi", "more"], session_id="conv-1")
        assert (await client.post("/evalkit/v1/runs", json=body)).json() == {"run_id": "sess-1"}
        status = (await client.get("/evalkit/v1/runs/sess-1")).json()
        trajectory = (await client.get("/evalkit/v1/runs/sess-1/trajectory")).json()
    assert status["status"] == "failed"
    assert trajectory == conversation_trajectory([("more", "reply 2: more")], "conv-1")
