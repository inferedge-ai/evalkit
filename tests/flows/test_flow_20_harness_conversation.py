from collections.abc import Iterator

import pytest

from tests.fake_harness import FakeHarness
from tests.flows.helpers_01_06 import (
    RUBRICS,
    Live,
    api,
    build_live,
    experiment_id,
    stub_judges_module,
)
from tests.flows.helpers_01_06 import Cli as FlowCli

__all__ = ["stub_judges_module"]

CHAT = (
    "cases:\n"
    "  - id: chat-1\n"
    "    input: {question: 'Hi, my order arrived broken.'}\n"
    "    conversation:\n"
    "      user:\n"
    "        mode: scripted\n"
    "        turns: ['The order number is 123.', 'Thanks.']\n"
    f"{RUBRICS}"
)


@pytest.fixture(scope="module")
def live(tmp_path_factory, stub_judges_module, module_db_url) -> Iterator[Live]:
    yield from build_live(tmp_path_factory, module_db_url, FakeHarness(conversation="stateful"))


@pytest.fixture
def cli(live, monkeypatch, tmp_path) -> FlowCli:
    return FlowCli(live, monkeypatch, tmp_path)


def test_flow_20_a_conversation_case_is_one_eval_run_and_no_app_runs(cli):
    cli.suite("chat20", {"a.yaml": CHAT})
    cli.ok("sync", "chat20", "--workspace", "dev")
    out = cli.ok("run", "chat20@dev", "--agent", "ouragent@dev")
    assert "completed (1/1 ran, 1/1 evaluated)" in out
    exp_id = experiment_id(out)

    [(session_id, turn_runs)] = cli.live.fake.sessions.items()
    assert len(turn_runs) == 3
    with api(cli.live, "admin") as admin:
        [run] = admin.get(f"/api/experiments/{exp_id}/runs").json()
        agent_run = run["agent_run"]
        assert agent_run["status"] == "completed"
        assert agent_run["harness_run_id"] == turn_runs[-1]
        assert agent_run["session_id"] == session_id
        conversation = agent_run["metrics"]["conversation"]
        assert conversation["turns"] == 3
        assert conversation["ended_by"] == "script_end"
        assert conversation["turn_run_ids"] == turn_runs

        scorecard = admin.get(f"/api/experiments/{exp_id}/scorecard").json()
        [row] = scorecard["cases"]
        assert row["case_id"] == "chat-1" and not row["run_errors"]

        cli.live.fake.runs["app-1"] = {"session_id": "someone-else"}
        apps = admin.get(
            "/api/agents/ouragent@dev/runs", params={"source": "app", "limit": 200}
        ).json()
        assert [r["run_id"] for r in apps["runs"]] == ["app-1"]
        evals = admin.get(
            "/api/agents/ouragent@dev/runs", params={"source": "eval", "limit": 200}
        ).json()
        assert [r["run_id"] for r in evals["runs"]] == [turn_runs[-1]]
