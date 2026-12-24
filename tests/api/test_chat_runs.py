from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from evalkit.api.jobs import app_run_services
from evalkit.core import pull
from evalkit.core.app_runs import store_app_runs
from evalkit.db.models import AgentRun
from tests.api.native_api import api_env
from tests.fake_harness import FakeHarness

RUNS = "/api/agents/fake@canonical/runs"
NOW = datetime.now(UTC).replace(microsecond=0)
CHAT_START = NOW - timedelta(hours=20)


class Chats:
    def __init__(self, client, harness, session_factory):
        self.client = client
        self.harness = harness
        self.session_factory = session_factory

    # A row as it was stored before evalkit kept these columns.
    async def forget_owners(self, **values) -> None:
        async with self.session_factory() as s:
            await s.execute(
                update(AgentRun).values(
                    user_id=None, org_id=None, session_started_at=None, **values
                )
            )
            await s.commit()

    def send(self, run_id: str, hours_ago: float, chat: str = "chat-a", **run) -> None:
        self.harness.runs[run_id] = {
            "polls": 0,
            "stopped": False,
            "payload": {},
            "model": "m",
            "session_id": chat,
            "session_started_at": CHAT_START,
            "user_id": "u-1",
            "org_id": "org-a",
            "created_at": NOW - timedelta(hours=hours_ago),
            **run,
        }

    async def store(self) -> int:
        services = app_run_services(self.client.app.state)
        listed = (await self.client.get("/api/agents")).json()
        agent_id = next(a["id"] for a in listed if a["ref"] == "fake@canonical")
        agent = await services.agent("default", agent_id)
        return (await store_app_runs(services.deps("default"), agent)).stored

    async def page(self, **params) -> dict:
        resp = await self.client.get(RUNS, params={"source": "app", **params})
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def ids(self, **params) -> list[str]:
        return [run["run_id"] for run in (await self.page(**params))["runs"]]


@pytest.fixture(params=[False, True], ids=["harness-filters", "harness-ignores-window"])
async def chats(tmp_path, stub_judges, session_factory, request):
    harness = FakeHarness(ignore_time_filter=request.param)
    async with api_env(tmp_path, session_factory, harness) as (client, _):
        yield Chats(client, harness, session_factory)


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


async def test_a_stored_run_lists_its_owner_and_session(chats):
    chats.send("m1", hours_ago=2)
    assert await chats.store() == 1
    page = await chats.page()
    [run] = page["runs"]
    assert (run["run_id"], run["stored"], run["status"]) == ("m1", True, "completed")
    assert (run["user_id"], run["org_id"], run["session_id"]) == ("u-1", "org-a", "chat-a")
    assert datetime.fromisoformat(run["session_started_at"]) == CHAT_START
    assert datetime.fromisoformat(run["created_at"]) == NOW - timedelta(hours=2)


async def test_a_chat_with_a_newer_message_than_the_stored_one_is_listed_once(chats):
    chats.send("m1", hours_ago=5)
    await chats.store()
    chats.send("m2", hours_ago=1)
    page = await chats.page()
    assert [(r["run_id"], r["stored"]) for r in page["runs"]] == [("m2", False)]
    assert page["total"] == 1
    assert await chats.store() == 1
    page = await chats.page()
    assert [(r["run_id"], r["stored"]) for r in page["runs"]] == [("m2", True)]


async def test_a_harness_that_dates_runs_by_their_session_lists_a_chat_once(chats):
    chats.send("m1", hours_ago=5)
    await chats.store()
    chats.harness.runs = {}
    chats.send("m2", hours_ago=5)
    chats.send("m1", hours_ago=5)
    assert await chats.ids() == ["m2"]


async def test_owner_filters_find_stored_runs_while_the_harness_is_down(chats):
    chats.send("m1", hours_ago=3)
    chats.send("n1", hours_ago=2, chat="chat-b", user_id="u-2", org_id="org-b")
    assert await chats.store() == 2
    chats.harness.down_with = 503
    for owner, run_id in (({"user_id": "u-1"}, "m1"), ({"org_id": "org-b"}, "n1")):
        page = await chats.page(**owner)
        assert [r["run_id"] for r in page["runs"]] == [run_id]
        assert page["total"] == 1 and page["harness_note"]
    assert await chats.ids(user_id="u-1", org_id="org-b") == []


async def test_a_window_dates_a_chat_by_its_last_message(chats):
    chats.send("m1", hours_ago=10)
    chats.send("m2", hours_ago=1)
    await chats.store()
    assert await chats.ids(since=ago(2)) == ["m2"]
    assert await chats.ids(since=ago(12), until=ago(5)) == []


async def test_a_session_window_dates_a_chat_by_its_start(chats):
    chats.send("m1", hours_ago=10)
    chats.send("m2", hours_ago=1)
    chats.send("n1", hours_ago=2, chat="chat-b", session_started_at=NOW - timedelta(hours=3))
    around_start = {"session_since": ago(21), "session_until": ago(19)}
    assert await chats.ids(**around_start) == ["m2"]
    await chats.store()
    assert await chats.ids(**around_start) == ["m2"]
    assert await chats.ids(session_since=ago(4)) == ["n1"]
    assert await chats.ids(**around_start, since=ago(0.5)) == []


async def test_a_run_without_a_session_start_uses_its_own_time(chats):
    chats.send("r1", hours_ago=2, session_id=None, session_started_at=None)
    assert await chats.ids(session_since=ago(3)) == ["r1"]
    await chats.store()
    assert await chats.ids(session_since=ago(3)) == ["r1"]
    assert await chats.ids(session_since=ago(1)) == []


async def test_a_search_matching_an_older_message_finds_the_stored_chat(chats):
    chats.harness.search_titles = True
    chats.harness.titles |= {"m1": "refund policy", "m2": "thanks"}
    chats.send("m1", hours_ago=10)
    chats.send("m2", hours_ago=1)
    assert await chats.ids(query="refund") == ["m1"]
    await chats.store()
    page = await chats.page(query="refund")
    assert [(r["run_id"], r["stored"]) for r in page["runs"]] == [("m2", True)]
    assert page["total"] == 1
    assert await chats.ids(query="refund", since=ago(2)) == []
    assert await chats.ids(query="refund", until=ago(5)) == []
    assert await chats.ids(query="nothing") == []


async def test_owner_filters_find_a_run_stored_without_its_owner(chats):
    chats.send("m1", hours_ago=2)
    await chats.store()
    await chats.forget_owners()
    for owner in ({"user_id": "u-1"}, {"org_id": "org-a"}):
        [run] = (await chats.page(**owner))["runs"]
        assert (run["run_id"], run["stored"], run["status"]) == ("m1", True, "completed")


async def test_the_total_of_a_session_window_counts_only_that_window(chats, monkeypatch):
    if chats.harness.ignore_time_filter:
        pytest.skip("a harness that ignores since counts its whole history")
    monkeypatch.setattr(pull, "HARNESS_PAGE", 2)
    for i in range(6):
        chats.send(f"r{i}", hours_ago=i + 1, chat=f"chat-{i}", session_started_at=None)
    assert (await chats.page(session_since=ago(4.5), limit=1))["total"] == 4
