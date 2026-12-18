import httpx2
import pytest

from tests.api.test_otel import PROTO, otlp_payload
from tests.fake_agents import reference_mapping
from tests.flows.helpers_12_17 import DEV, live_stack


@pytest.fixture
def live(db_url, tmp_path, monkeypatch, stub_judges):
    with live_stack(db_url, tmp_path, monkeypatch) as stack:
        admin = stack.http()
        created = admin.post(
            "/api/agents",
            json={
                "workspace": DEV,
                "name": "deployed",
                "trajectory_source": "otel",
                "mapping": reference_mapping(),
            },
        )
        assert created.status_code == 200, created.text
        yield stack


def bearer(live, token: str) -> httpx2.Client:
    return httpx2.Client(base_url=live.url, headers={"Authorization": f"Bearer {token}"})


def export(client: httpx2.Client, session_id: str, agent: str | None = None) -> httpx2.Response:
    headers = {**PROTO, **({"X-Evalkit-Agent": agent} if agent else {})}
    return client.post("/api/otel/v1/traces", content=otlp_payload(session_id), headers=headers)


def test_flow_12_tracing_token_exports_its_workspaces_agents_and_dies_on_revoke(live):
    created = live.run("tokens", "create", "--workspace", DEV, "--name", "deploy")
    assert created.exit_code == 0, created.output
    secret = next(line for line in created.output.splitlines() if line.startswith("ekt_"))
    assert secret.startswith(f"ekt_default_{DEV}_")
    headers = f"OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20{secret}'"
    assert headers in created.output
    assert f"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT={live.url}/api/otel/v1/traces" in created.output
    listed = live.run("tokens", "list", "--workspace", DEV).output
    shown = f"{secret[: len(f'ekt_default_{DEV}_') + 8]}…"
    assert "deploy" in listed and shown in listed and secret not in listed
    bound = bearer(live, secret)
    assert export(bound, "s-1", "deployed").status_code == 200
    session = live.http().get(f"/api/agents/deployed@{DEV}/sessions/s-1/trajectory").json()
    assert session["span_count"] == 2 and session["root_present"]
    other = export(bound, "s-2", "myagent@akshat")
    assert other.status_code == 403
    assert f"token is bound to @{DEV}" in other.json()["detail"]
    assert bound.get("/api/datasets").status_code == 401
    token_id = listed.split()[0]
    assert live.run("tokens", "revoke", token_id, "--workspace", DEV).exit_code == 0
    assert export(bound, "s-3", "deployed").status_code == 401


def test_flow_12_agents_must_exist_and_tokens_follow_workspace_writes(live):
    admin, alice = live.http(), live.http("alice")
    path = f"/api/workspaces/{DEV}/tracing-tokens"
    token = admin.post(path, json={"name": "deploy"}).json()
    bound = bearer(live, token["token"])
    unknown = export(bound, "x", "ghost")
    assert unknown.status_code == 404
    assert "create it with evalkit agents create" in unknown.json()["detail"]
    assert export(admin, "x", f"ghost@{DEV}").status_code == 404
    no_agent = export(bound, "x")
    assert no_agent.status_code == 400 and "evalkit.agent" in no_agent.json()["detail"]
    assert alice.post(path, json={"name": "alice's"}).status_code == 403
    assert alice.delete(f"{path}/{token['id']}").status_code == 403
    assert export(alice, "x", "myagent@akshat").status_code == 403
    live.run("workspaces", "members", "add", DEV, "alice", "--role", "writer")
    mine = alice.post(path, json={"name": "alice's"})
    assert mine.status_code == 200, mine.text
    assert alice.delete(f"{path}/{token['id']}").status_code == 200
    assert [t["name"] for t in admin.get(path).json()] == ["alice's"]
    agents = {a["ref"] for a in admin.get("/api/agents").json()}
    assert f"ghost@{DEV}" not in agents


def test_flow_12_runs_browser_lists_sessions_for_otel_agents(live):
    path = f"/api/workspaces/{DEV}/tracing-tokens"
    token = live.http().post(path, json={"name": "deploy"}).json()["token"]
    bound = bearer(live, token)
    for session_id in ("abc-1", "abc-2", "zzz-1"):
        assert export(bound, session_id, "deployed").status_code == 200
    admin = live.http()
    listed = admin.get(f"/api/agents/deployed@{DEV}/runs").json()
    assert {r["run_id"] for r in listed["runs"]} == {"abc-1", "abc-2", "zzz-1"}
    prefix = admin.get(f"/api/agents/deployed@{DEV}/runs", params={"query": "abc"}).json()
    assert {r["run_id"] for r in prefix["runs"]} == {"abc-1", "abc-2"}
    none = admin.get(f"/api/agents/deployed@{DEV}/runs", params={"no_session": "true"}).json()
    assert none["runs"] == []
    doc = admin.get(f"/api/agents/deployed@{DEV}/runs/abc-1/trajectory").json()
    assert doc["extra"]["trajectory_source"] == "otel"
    assert admin.get(f"/api/agents/nope@{DEV}/runs").status_code == 404
