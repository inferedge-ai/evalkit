import httpx2
import pytest
from sqlalchemy import select

from evalkit.db.models import AuthToken, User
from tests.api.native_api import api_env, login_as
from tests.fake_harness import FakeHarness
from tests.identity import mint_agent_token, seed_agent


@pytest.fixture
async def api(tmp_path, stub_judges, session_factory):
    async with api_env(tmp_path, session_factory, FakeHarness()) as (client, _env):
        for name, workspace in (("sdk", "admin"), ("x", "admin"), ("x", "alice")):
            await seed_agent(session_factory, name, workspace, harness_url=None)
        yield client


def bearer(client: httpx2.AsyncClient, token: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=client._transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def test_agent_tokens_are_no_longer_minted(api):
    minted = await api.post("/api/tokens", json={"agent": "sdk@admin"})
    assert minted.status_code == 410
    assert "evalkit tokens create --workspace" in minted.json()["detail"]


async def test_list_use_and_revoke_an_existing_agent_token(api, session_factory):
    body = await mint_agent_token(session_factory, "sdk@admin")
    listed = (await api.get("/api/tokens")).json()
    assert [t["agent"] for t in listed] == ["sdk@admin"] and listed[0]["created_by"] == "admin"
    other = bearer(api, body["token"])
    assert (await other.get("/api/datasets")).status_code == 403
    assert (await other.get("/api/auth/me")).status_code == 403
    assert (await api.delete(f"/api/tokens/{body['id']}")).json() == {"ok": True}
    assert (await other.get("/api/datasets")).status_code == 401
    await other.aclose()


async def test_non_admins_list_and_revoke_only_their_own_agent_tokens(api, session_factory):
    alice = await login_as(api, "alice", "password")
    async with session_factory() as session:
        alice_id = await session.scalar(select(User.id).where(User.username == "alice"))
    mine = await mint_agent_token(session_factory, "x@alice", user_id=alice_id)
    admins = await mint_agent_token(session_factory, "x@admin")
    assert [t["id"] for t in (await alice.get("/api/tokens")).json()] == [mine["id"]]
    assert (await alice.delete(f"/api/tokens/{admins['id']}")).status_code == 404
    assert (await alice.delete(f"/api/tokens/{mine['id']}")).status_code == 200
    await alice.aclose()


async def test_agent_token_row_has_kind_agent(api, session_factory):
    await mint_agent_token(session_factory, "sdk@admin")
    async with session_factory() as session:
        kinds = (
            await session.scalars(select(AuthToken.kind).where(AuthToken.agent_id.isnot(None)))
        ).all()
    assert kinds == ["agent"]


async def fetch_revocations(session_factory) -> list[tuple[int, bool, int | None]]:
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(AuthToken.id, AuthToken.revoked_at, AuthToken.revoked_by)
                .where(AuthToken.kind == "agent")
                .order_by(AuthToken.id)
            )
        ).all()
    return [(token_id, at is not None, by) for token_id, at, by in rows]


async def test_revoke_keeps_the_row_and_refuses_the_token(api, session_factory):
    body = await mint_agent_token(session_factory, "sdk@admin")
    agent = bearer(api, body["token"])
    assert (await api.delete(f"/api/tokens/{body['id']}")).json() == {"ok": True}
    assert await fetch_revocations(session_factory) == [(body["id"], True, 1)]
    assert (await api.get("/api/tokens")).json() == []
    assert (await api.delete(f"/api/tokens/{body['id']}")).status_code == 404
    assert (await agent.post("/api/otel/v1/traces", content=b"")).status_code == 401
    await agent.aclose()


async def test_archiving_an_agent_revokes_its_tokens(api, session_factory):
    kept = await mint_agent_token(session_factory, "x@admin")
    body = await mint_agent_token(session_factory, "sdk@admin")
    agent = bearer(api, body["token"])
    assert (await api.post("/api/agents/sdk@admin/archive")).status_code == 200
    assert await fetch_revocations(session_factory) == [
        (kept["id"], False, None),
        (body["id"], True, 1),
    ]
    assert [t["id"] for t in (await api.get("/api/tokens")).json()] == [kept["id"]]
    assert (await agent.post("/api/otel/v1/traces", content=b"")).status_code == 401
    await agent.aclose()
