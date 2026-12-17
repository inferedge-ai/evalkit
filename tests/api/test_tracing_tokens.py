import asyncio

import pytest
from sqlalchemy import select

from evalkit.contracts.enums import TrajectorySource, WorkspaceRole
from evalkit.db.models import TracingToken
from evalkit.db.tokens import TracingTokens
from evalkit.db.workspaces import WorkspaceStore
from tests.api.native_api import api_env, login_as
from tests.api.test_otel import (
    PROTO,
    bearer,
    export,
    otlp_payload,
    span_count,
    two_agent_payload,
)
from tests.fake_agents import reference_mapping
from tests.fake_harness import FakeHarness
from tests.identity import seed_agent

PATH = "/api/workspaces/admin/tracing-tokens"


@pytest.fixture
async def api(tmp_path, stub_judges, session_factory):
    async with api_env(tmp_path, session_factory, FakeHarness()) as (client, _env):
        for name, workspace in (
            ("chat", "admin"),
            ("tagging", "admin"),
            ("worker", "admin"),
            ("team", "canonical"),
        ):
            await seed_agent(
                session_factory,
                name,
                workspace,
                harness_url=None,
                trajectory_source=TrajectorySource.OTEL,
                mapping=reference_mapping(),
            )
        yield client


async def test_create_list_and_revoke(api, session_factory):
    created = await api.post(PATH, json={"name": " finagent prod ", "description": "eu"})
    assert created.status_code == 200, created.text
    body = created.json()
    head = "ekt_default_admin_"
    assert body["token"].startswith(head) and len(body["token"]) > len(head) + 40
    assert body["prefix"] == body["token"][: len(head) + 8]
    assert (body["name"], body["description"], body["workspace"]) == (
        "finagent prod",
        "eu",
        "admin",
    )
    assert body["created_by"] == "admin" and body["last_used_at"] is None
    listed = (await api.get(PATH)).json()
    assert [t["id"] for t in listed] == [body["id"]] and "token" not in listed[0]
    async with session_factory() as session:
        stored = await session.scalar(select(TracingToken).where(TracingToken.id == body["id"]))
    assert stored is not None and body["token"] not in (stored.token_hash, stored.prefix)
    assert (await api.delete(f"{PATH}/{body['id']}")).json() == {"ok": True}
    assert (await api.get(PATH)).json() == []
    assert (await api.delete(f"{PATH}/{body['id']}")).status_code == 404


async def test_the_workspace_label_keeps_only_header_safe_characters(api, session_factory):
    await WorkspaceStore(session_factory, "default").create_shared("team.eu_1", 1)
    body = (await api.post("/api/workspaces/team.eu_1/tracing-tokens", json={"name": "t"})).json()
    assert body["token"].startswith("ekt_default_team.eu_1_")
    store = TracingTokens(session_factory, "default")
    ws = await WorkspaceStore(session_factory, "default").get_by_name("admin")
    token, _ = await store.create(
        workspace_id=ws.id, workspace="ä b/c", name="odd", description=None, user_id=1
    )
    assert token.startswith("ekt_default_--b-c_")


async def test_names_are_unique_among_live_tokens(api):
    first = (await api.post(PATH, json={"name": "prod"})).json()
    again = await api.post(PATH, json={"name": "prod"})
    assert again.status_code == 409 and "prod" in again.json()["detail"]
    assert (await api.post(PATH, json={"name": "  "})).status_code == 400
    assert (await api.post(PATH, json={"name": ""})).status_code == 422
    await api.delete(f"{PATH}/{first['id']}")
    assert (await api.post(PATH, json={"name": "prod"})).status_code == 200


async def test_concurrent_creates_with_one_name_give_one_token(api):
    first, second = await asyncio.gather(
        api.post(PATH, json={"name": "race"}), api.post(PATH, json={"name": "race"})
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    long = await api.post(PATH, json={"name": "long", "description": "x" * 1001})
    assert long.status_code == 422


async def test_only_writers_create_and_revoke(api, session_factory):
    alice = await login_as(api, "alice", "password")
    shared = "/api/workspaces/canonical/tracing-tokens"
    created = (await api.post(shared, json={"name": "admin's"})).json()
    assert (await alice.post(shared, json={"name": "mine"})).status_code == 403
    assert (await alice.post(PATH, json={"name": "mine"})).status_code == 403
    assert (await alice.delete(f"{shared}/{created['id']}")).status_code == 403
    assert [t["name"] for t in (await alice.get(shared)).json()] == ["admin's"]
    await WorkspaceStore(session_factory, "default").add_member(
        "canonical", "alice", WorkspaceRole.WRITER, granted_by=1
    )
    assert (await alice.post(shared, json={"name": "mine"})).status_code == 200
    assert (await alice.delete(f"{shared}/{created['id']}")).status_code == 200
    own = await alice.post("/api/workspaces/alice/tracing-tokens", json={"name": "laptop"})
    assert own.status_code == 200
    assert (await alice.delete(f"{shared}/{own.json()['id']}")).status_code == 404
    await alice.aclose()


async def test_one_token_exports_for_every_agent_of_its_workspace(api):
    token = (await api.post(PATH, json={"name": "deploy"})).json()
    client = bearer(api, token["token"])
    assert await export(client, two_agent_payload(), {**PROTO, "X-Evalkit-Agent": "worker"}) == 200
    assert await span_count(api, "chat@admin", "c-1") == 1
    assert await span_count(api, "tagging@admin", "t-1") == 1
    assert await span_count(api, "worker@admin", "h-1") == 1
    named = otlp_payload(session_id="n-1", agent_attr="chat@admin")
    assert await export(client, named, PROTO) == 200
    used = (await api.get(PATH)).json()[0]
    assert used["last_used_at"] is not None
    await client.aclose()


async def test_a_token_refuses_agents_outside_its_workspace(api):
    token = (await api.post(PATH, json={"name": "deploy"})).json()
    client = bearer(api, token["token"])
    assert await export(client, two_agent_payload(resource_agent="team@canonical"), PROTO) == 403
    assert await export(client, otlp_payload(agent_attr="team@canonical"), PROTO) == 403
    assert await export(client, otlp_payload(agent_attr="ghost"), PROTO) == 404
    assert await span_count(api, "chat@admin", "c-1") == 0
    assert (await api.post("/api/agents/worker@admin/archive")).status_code == 200
    assert await export(client, otlp_payload(agent_attr="worker"), PROTO) == 409
    assert (await api.delete(f"{PATH}/{token['id']}")).status_code == 200
    assert await export(client, otlp_payload(agent_attr="chat"), PROTO) == 401
    await client.aclose()


async def test_a_tracing_token_reaches_only_the_collector(api):
    token = (await api.post(PATH, json={"name": "deploy"})).json()
    client = bearer(api, token["token"])
    assert (await client.get("/api/datasets")).status_code == 401
    assert (await client.get("/api/auth/me")).status_code == 401
    assert (await client.get(PATH)).status_code == 401
    await client.aclose()
