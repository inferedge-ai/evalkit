from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx2
import pytest

from evalkit.cli import runs_commands
from evalkit.cli.client import ApiClient
from evalkit.contracts.harness import RunList, RunListItem, RunListParams
from evalkit.core.agents import AgentDefinition
from evalkit.core.harness import HarnessClient

START = datetime(2026, 10, 5, tzinfo=UTC)
AGENT = cast(AgentDefinition, type("Agent", (), {"ref": "fake@admin"})())


def run(run_id: str, session_id: str, minute: int) -> RunListItem:
    return RunListItem(
        run_id=run_id, session_id=session_id, created_at=START + timedelta(minutes=minute)
    )


class StubHarness:
    def __init__(self, runs: list[RunListItem]):
        self.runs = runs

    async def list_runs(self, params: RunListParams) -> RunList:
        listed = [
            r
            for r in self.runs
            if params.until is None or (r.created_at is not None and r.created_at < params.until)
        ]
        page = listed[params.offset : params.offset + params.limit]
        return RunList(runs=page, total=len(listed))

    async def aclose(self) -> None:
        pass


class StubServer:
    def __init__(self, stored: set[str], eval_sessions: set[str], answers_sessions: bool = True):
        self.stored = stored
        self.eval_sessions = eval_sessions
        self.answers_sessions = answers_sessions
        self.lookups: list[int] = []

    def get(self, path: str, params: Any = None) -> httpx2.Response:
        if isinstance(params, dict):
            return httpx2.Response(200, json={"runs": [], "total": 0})
        self.lookups.append(len(params))
        asked = {name: {v for k, v in params if k == name} for name in ("run_id", "session_id")}
        body: dict[str, Any] = {"runs": [{"run_id": i} for i in asked["run_id"] & self.stored]}
        if self.answers_sessions:
            body["eval_sessions"] = sorted(asked["session_id"] & self.eval_sessions)
        return httpx2.Response(200, json=body)


def local_runs(
    server: StubServer,
    runs: list[RunListItem],
    *,
    source: str = "app",
    until: str | None = None,
    limit: int = 50,
) -> list[str]:
    filters = runs_commands._filters(source, None, until, None, None)
    rows, _, _ = runs_commands._local_rows(
        cast(ApiClient, server),
        AGENT,
        lambda _: cast(HarnessClient, StubHarness(runs)),
        filters,
        limit,
        0,
    )
    return [row["run_id"] for row in rows]


CONVERSATION = [
    run("t3", "conv-1", 4),
    run("t2", "conv-1", 3),
    run("a1", "chat-2", 2),
    run("t1", "conv-1", 1),
]


@pytest.mark.parametrize("source", ["app", "all"])
def test_runs_of_an_eval_session_are_left_out_when_its_scored_run_is_not_listed(source):
    server = StubServer({"t3"}, {"conv-1"})
    until = (START + timedelta(minutes=4)).isoformat()
    assert local_runs(server, CONVERSATION, source=source, until=until) == ["a1"]
    assert local_runs(server, CONVERSATION[1:], source=source) == ["a1"]


def test_the_lookup_asks_about_every_listed_run_and_session_in_batches():
    runs = [run(f"r{i}", f"s{i}", 200 - i) for i in range(120)]
    server = StubServer(set(), {"s0", "s119"})
    listed = local_runs(server, runs, limit=200)
    assert len(listed) == 118 and not {"r0", "r119"} & set(listed)
    assert sum(server.lookups) == 240 and max(server.lookups) <= 100


def test_a_server_that_does_not_answer_sessions_still_lists_runs():
    server = StubServer({"t3"}, {"conv-1"}, answers_sessions=False)
    assert local_runs(server, CONVERSATION[1:]) == ["t2", "a1"]
