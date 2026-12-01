import json
import time

import httpx2
import pytest
from cryptography.fernet import Fernet

from evalkit.db.crypto import SecretBox
from tests.fake_agents import reference_mapping
from tests.flows.helpers_12_17 import DEV, live_stack


@pytest.fixture
def live(db_url, tmp_path, monkeypatch, stub_judges):
    with live_stack(db_url, tmp_path, monkeypatch) as stack:
        yield stack


def finished(client: httpx2.Client, exp_id: int) -> dict:
    for _ in range(400):
        body = client.get(f"/api/experiments/{exp_id}").json()
        if body["status"] in ("completed", "failed"):
            return body
        time.sleep(0.05)
    raise AssertionError(f"experiment {exp_id} stuck in {body['status']}")


def test_flow_17_agents_create_edit_show_list_archive(live, tmp_path):
    created = live.run(
        "agents",
        "create",
        "ouragent2",
        "--workspace",
        DEV,
        "--harness-url",
        "http://h",
        "--repo-url",
        "https://git/x",
        "--max-concurrent-runs",
        "3",
    )
    assert created.exit_code == 0, created.output
    assert "ouragent2@dev  (shared, driven by server)" in created.output
    mine = live.run("agents", "create", "mine", "--harness-url", "http://h")
    assert "mine@admin  (personal, driven by cli)" in mine.output
    sdk = live.run("agents", "create", "coded")
    assert "coded@admin  (personal, driven by sdk)" in sdk.output
    mapping = tmp_path / "m.json"
    mapping.write_text(json.dumps(reference_mapping()))
    traced = live.run(
        "agents",
        "create",
        "traced",
        "--workspace",
        DEV,
        "--trajectory-source",
        "otel",
        "--mapping",
        str(mapping),
    )
    assert traced.exit_code == 0, traced.output
    admin = live.http()
    mappings = admin.get(f"/api/agents/traced@{DEV}/mappings").json()
    assert [(m["version"], m["status"]) for m in mappings] == [(1, "active")]
    no_mapping = live.run("agents", "create", "nomap", "--trajectory-source", "otel")
    assert no_mapping.exit_code == 1 and "mapping" in no_mapping.output
    assert (
        admin.post(
            "/api/agents", json={"workspace": DEV, "name": "nomap2", "trajectory_source": "otel"}
        ).status_code
        == 400
    )
    duplicate = admin.post("/api/agents", json={"workspace": DEV, "name": "ouragent2"})
    assert duplicate.status_code == 409
    negative = admin.post(
        "/api/agents",
        json={"workspace": DEV, "name": "neg", "settings": {"run_timeout_seconds": -1}},
    )
    assert negative.status_code in (400, 422) and "run_timeout_seconds" in negative.text
    provides = live.run("agents", "edit", f"ouragent2@{DEV}", "--provides", "trajectory=true")
    assert provides.exit_code == 1 and "provides" in provides.output
    edited = live.run("agents", "edit", f"ouragent2@{DEV}", "--trajectory-wait", "9")
    assert edited.exit_code == 0, edited.output
    shown = live.run("agents", "show", f"ouragent2@{DEV}").output
    assert "trajectory_wait_seconds 9" in shown and "max_concurrent_runs 3" in shown
    assert "https://git/x" in shown
    listed = live.run("agents", "list", "--workspace", DEV).output
    assert "ouragent2@dev" in listed and "mine@admin" not in listed
    assert live.run("agents", "archive", f"ouragent2@{DEV}").exit_code == 0
    assert "ouragent2@dev" not in live.run("agents", "list").output
    assert "ouragent2@dev" in live.run("agents", "list", "--archived").output
    run = admin.post(
        "/api/experiments", json={"dataset": f"finance@{DEV}", "agent": f"ouragent2@{DEV}"}
    )
    assert run.status_code == 409
    missing = admin.get(f"/api/agents/nope@{DEV}")
    assert missing.status_code == 404


def test_flow_17_write_permissions_and_open_reads(live):
    alice = live.http("alice")
    agent = {"workspace": DEV, "name": "a", "harness_url": "http://h"}
    assert alice.post("/api/agents", json=agent).status_code == 403
    assert alice.post("/api/agents", json={**agent, "workspace": "akshat"}).status_code == 403
    assert alice.post("/api/agents", json={**agent, "workspace": "alice"}).status_code == 200
    assert live.http().post("/api/agents", json={**agent, "workspace": "akshat"}).status_code == 403
    assert alice.get("/api/agents/myagent@akshat").status_code == 200
    assert alice.get(f"/api/agents/ouragent@{DEV}").status_code == 200
    shared_run = {
        "dataset": f"finance@{DEV}",
        "agent": f"ouragent@{DEV}",
        "selection": {"case_ids": ["case-1"]},
    }
    not_a_member = alice.post("/api/experiments", json=shared_run)
    assert not_a_member.status_code == 403
    started = live.http().post("/api/experiments", json=shared_run)
    assert started.status_code == 200, started.text
    foreign = alice.post(
        "/api/experiments",
        json={
            "dataset": f"finance@{DEV}",
            "agent": "myagent@akshat",
            "capabilities": live.fake.capabilities,
            "holder": "cli:alice@x:1",
        },
    )
    assert foreign.status_code == 403
    unknown = live.http().post(
        "/api/experiments", json={"dataset": f"finance@{DEV}", "agent": f"ghost@{DEV}"}
    )
    assert unknown.status_code == 404
    assert "create it with evalkit agents create" in unknown.json()["detail"]


def test_flow_17_remote_evaluators_and_the_experiment_snapshot(live):
    created = live.run(
        "evaluators",
        "create",
        "compliance",
        "--workspace",
        DEV,
        "--endpoint",
        "http://e/eval",
        "--kind",
        "gauge",
        "--timeout",
        "30",
    )
    assert created.exit_code == 0, created.output
    assert "compliance@dev (gauge)" in created.output
    listed = live.run("evaluators", "list", "--workspace", DEV).output
    assert "compliance@dev" in listed and "http://e/eval" in listed
    assert (
        live.http()
        .post(
            "/api/evaluators",
            json={
                "workspace": DEV,
                "name": "compliance",
                "kind": "score",
                "settings": {"endpoint": "http://x"},
            },
        )
        .status_code
        == 409
    )
    alice = live.http("alice")
    assert (
        alice.post(
            "/api/evaluators",
            json={
                "workspace": DEV,
                "name": "x",
                "kind": "score",
                "settings": {"endpoint": "http://x"},
            },
        ).status_code
        == 403
    )

    admin = live.http()
    exp = admin.post(
        "/api/experiments",
        json={
            "dataset": f"finance@{DEV}",
            "agent": f"ouragent@{DEV}",
            "selection": {"case_ids": ["case-1"]},
        },
    ).json()
    done = finished(admin, exp["id"])
    snapshot = done["config"]["snapshot"]["remote_evaluators"]
    assert snapshot["compliance"] == {"endpoint": "http://e/eval", "timeout_seconds": 30}
    assert "required_tool_calls" in snapshot
    runs = admin.get(f"/api/experiments/{exp['id']}/runs").json()
    names = {e["name"]: e for r in runs for e in r["evaluations"]}
    assert names["required_tool_calls"]["source"] == "remote"
    assert names["required_tool_calls"]["error"] is None

    edited = live.run("evaluators", "edit", f"compliance@{DEV}", "--timeout", "99")
    assert edited.exit_code == 0, edited.output
    assert live.run("evaluators", "archive", f"compliance@{DEV}").exit_code == 0
    assert "compliance" not in live.run("evaluators", "list", "--workspace", DEV).output
    again = admin.get(f"/api/experiments/{exp['id']}").json()["config"]["snapshot"]
    assert again["remote_evaluators"]["compliance"]["timeout_seconds"] == 30


def test_flow_17_trace_sources_are_admin_only_and_hide_keys(live, monkeypatch):
    live.app.state.box = SecretBox(Fernet.generate_key().decode())
    monkeypatch.setenv("PHX_KEY", "very-secret")
    created = live.run(
        "trace-sources", "create", "phx", "--url", "https://phx", "--api-key-env", "PHX_KEY"
    )
    assert created.exit_code == 0, created.output
    listed = live.run("trace-sources", "list").output
    assert listed.split()[:3] == ["phx", "phoenix", "https://phx"]
    assert "very-secret" not in json.dumps(live.http().get("/api/trace-sources").json())
    assert live.run("trace-sources", "edit", "phx", "--url", "https://phx2").exit_code == 0
    assert "https://phx2" in live.run("trace-sources", "list").output
    live.as_user("alice")
    assert live.run("trace-sources", "create", "x", "--url", "u").exit_code == 1
    assert live.run("trace-sources", "archive", "phx").exit_code == 1
    live.as_user("admin")
    assert live.run("trace-sources", "archive", "phx").exit_code == 0


def test_flow_17_server_keys_come_from_the_database(live):
    admin = live.http()
    created = admin.post(
        "/api/agents", json={"workspace": DEV, "name": "nokey", "harness_url": live.harness_url}
    )
    assert created.status_code == 200 and created.json()["has_api_key"] is False
    run = {"dataset": f"finance@{DEV}", "agent": f"nokey@{DEV}"}
    no_key = admin.post("/api/experiments", json=run)
    assert no_key.status_code == 502 and "401" in no_key.json()["detail"]
    keyed = admin.patch(f"/api/agents/nokey@{DEV}", json={"api_key": "client-key"})
    assert keyed.json()["has_api_key"] is True
    started = admin.post("/api/experiments", json=run)
    assert started.status_code == 200, started.text
    assert not any("nokey" in w for w in started.json()["warnings"])
    judged = admin.post(
        "/api/experiments",
        json={**run, "judge": {"provider": "nokey-judge", "model": "m"}},
    )
    assert judged.status_code == 400
    assert judged.json()["detail"].startswith("nokey-judge is not a registered LLM provider")


def test_flow_17_key_commands_store_keys_and_providers(live):
    live.monkeypatch.setenv("NEW_AGENT_KEY", "client-key")
    live.monkeypatch.setenv("OPENAI_KEY", "sk")
    live.http().post(f"/api/workspaces/{DEV}/members", json={"username": "alice", "role": "writer"})
    live.as_user("alice")
    assert "Check this URL before saving" in live.run("agents", "create", "--help").output
    created = live.run(
        "agents",
        "create",
        "keyed",
        "--workspace",
        DEV,
        "--harness-url",
        live.harness_url,
        "--api-key-env",
        "NEW_AGENT_KEY",
    )
    assert created.exit_code == 0, created.output
    assert "api key            set" in created.output
    cleared = live.run("agents", "edit", f"keyed@{DEV}", "--clear-api-key")
    assert "api key            not set" in cleared.output
    missing = live.run("agents", "edit", f"keyed@{DEV}", "--api-key-env", "NOT_SET_ANYWHERE")
    assert missing.exit_code == 1 and "NOT_SET_ANYWHERE" in missing.output
    evaluator = live.run(
        "evaluators",
        "create",
        "keyed_eval",
        "--workspace",
        DEV,
        "--endpoint",
        "http://e",
        "--api-key-env",
        "NEW_AGENT_KEY",
    )
    assert evaluator.exit_code == 0, evaluator.output
    assert "api key   set" in live.run("evaluators", "show", f"keyed_eval@{DEV}").output
    assert live.run("evaluators", "archive", f"keyed_eval@{DEV}").exit_code == 0
    assert live.run("evaluators", "restore", f"keyed_eval@{DEV}").exit_code == 0
    refused = live.run("llm-providers", "create", "openai", "--base-url", "http://o/v1")
    assert refused.exit_code == 1

    live.as_user("admin")
    provider = live.run(
        "llm-providers",
        "create",
        "openai",
        "--base-url",
        "http://o/v1",
        "--api-type",
        "litellm_proxy",
        "--api-key-env",
        "OPENAI_KEY",
    )
    assert provider.exit_code == 0, provider.output
    assert "api type  litellm_proxy" in live.run("llm-providers", "show", "openai").output
    listed = live.run("llm-providers", "list").output
    assert "openai" in listed and "key set" in listed and "sk" not in listed.split()
    judge = live.run(
        "judge-default",
        "set",
        "--provider",
        "openai",
        "--model",
        "gpt-5",
        "--effort",
        "low",
        "--param",
        "temperature=0",
        "--param",
        "service_tier=flex",
    )
    assert judge.exit_code == 0, judge.output
    shown = live.run("judge-default", "show").output
    assert "gpt-5" in shown and "low" in shown
    assert '{"temperature": 0, "service_tier": "flex"}' in shown
    reset = live.run("judge-default", "set", "--provider", "openai", "--model", "gpt-5")
    assert reset.exit_code == 0, reset.output
    shown = live.run("judge-default", "show").output
    assert "low" not in shown and "temperature" not in shown
    bad = live.run("judge-default", "set", "--provider", "openai", "--model", "m", "--param", "x")
    assert bad.exit_code == 1 and "key=value" in bad.output
    assert live.run("llm-providers", "archive", "openai").exit_code == 1
