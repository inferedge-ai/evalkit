import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from evalkit.api.access import build_tenant_stores
from evalkit.api.deps import get_allow_private_endpoints
from evalkit.api.server_keys import server_keys
from evalkit.api.trace_checks import check_import_target
from evalkit.contracts.enums import TraceProvider
from evalkit.contracts.settings import AgentSettings
from evalkit.core.endpoints import BlockedEndpoint, EndpointRule, UnsafeUrlPart
from evalkit.db.trace_sources import ResolvedTraceSource
from tests.api.native_api import api_env
from tests.fake_harness import FakeHarness

MANAGED = "http://gateway.internal:4000"
OPEN = EndpointRule(allow_private=True)
RUN = {"dataset": "finance@canonical", "agent": "fake@canonical"}
INTERNAL = [
    f"{MANAGED}/key/list",
    "http://GATEWAY.INTERNAL:4000",
    "http://169.254.169.254",
    "http://10.0.0.1",
    "http://localhost:4000",
]


def refuse_private() -> bool:
    return False


@pytest.fixture
async def api(tmp_path, stub_judges, session_factory):
    async with api_env(tmp_path, session_factory, FakeHarness()) as (client, _env):
        app = client._transport.app  # type: ignore[attr-defined]
        app.dependency_overrides[get_allow_private_endpoints] = refuse_private
        app.state.cfg.trusted_llm_endpoints = [MANAGED]
        yield client


async def add_managed_provider(api) -> None:
    stores = build_tenant_stores(api._transport.app.state, "default")
    await stores.providers.create("gateway", MANAGED, stores.keys.seal("sk-gw"), "litellm_proxy")


@pytest.mark.parametrize("url", INTERNAL)
async def test_agents_trace_sources_and_evaluators_never_reach_an_internal_url(api, url):
    evaluator = {"workspace": "canonical", "kind": "score"}
    requests = [
        ("POST", "/api/agents", {"workspace": "canonical", "name": "m", "harness_url": url}),
        ("PATCH", "/api/agents/fake@canonical", {"harness_url": url}),
        ("POST", "/api/evaluators", {**evaluator, "name": "m", "settings": {"endpoint": url}}),
        ("POST", "/api/trace-sources", {"name": "m", "provider": "phoenix", "url": url}),
    ]
    if url != "http://GATEWAY.INTERNAL:4000":
        requests.append(("POST", "/api/llm-providers", {"name": "m", "base_url": url}))
    for method, path, body in requests:
        refused = await api.request(method, path, json=body)
        assert refused.status_code == 400, (method, path, refused.text)


def not_public_answer(url: str) -> str:
    return (
        f"{url} is not a public address; the operator can allow it with "
        "allow_private_endpoints: true or trusted_endpoints"
    )


async def test_a_new_provider_at_the_managed_address_is_refused_like_a_private_one(api):
    for url in (MANAGED, f"{MANAGED}/", "HTTP://Gateway.Internal:4000", "http://10.0.0.1:4000"):
        refused = await api.post("/api/llm-providers", json={"name": "mine", "base_url": url})
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"] == not_public_answer(url)
    other_path = await api.post(
        "/api/llm-providers", json={"name": "mine", "base_url": f"{MANAGED}/key/generate"}
    )
    assert other_path.status_code == 400, other_path.text


async def test_a_managed_provider_hides_its_address_and_keeps_it(api):
    await add_managed_provider(api)
    shown = (await api.get("/api/llm-providers/gateway")).json()
    assert shown == {
        "name": "gateway",
        "base_url": None,
        "api_type": "litellm_proxy",
        "has_api_key": True,
        "archived": False,
        "managed": True,
    }
    listed = await api.get("/api/llm-providers")
    assert "gateway.internal" not in listed.text
    assert {p["name"]: p["managed"] for p in listed.json()} == {"gateway": True, "judge": False}
    for change in (
        {"base_url": "https://api.openai.com/v1"},
        {"api_type": "openai"},
        {"api_key": "sk-mine"},
        {"api_key": None},
    ):
        refused = await api.patch("/api/llm-providers/gateway", json=change)
        assert refused.status_code == 403, (change, refused.text)
        assert refused.json()["detail"] == (
            "gateway is managed by the server; its address, API type and key can't be changed"
        )
    archived = await api.post("/api/llm-providers/gateway/archive")
    assert archived.status_code == 200 and archived.json()["base_url"] is None
    restored = await api.post("/api/llm-providers/gateway/restore")
    assert restored.status_code == 200 and restored.json()["managed"] is True
    stores = build_tenant_stores(api._transport.app.state, "default")
    assert (await stores.providers.get("gateway")).base_url == MANAGED


async def test_moving_a_provider_onto_the_managed_address_is_refused(api):
    moved = await api.patch("/api/llm-providers/judge", json={"base_url": MANAGED})
    assert moved.status_code == 400, moved.text
    assert moved.json()["detail"] == not_public_answer(MANAGED)


async def test_a_server_run_reaches_only_the_managed_provider(api):
    await add_managed_provider(api)
    stores = build_tenant_stores(api._transport.app.state, "default")
    agent = (await stores.agents.get("fake@canonical")).model_copy(update={"harness_url": None})
    rule = EndpointRule(allow_private=False, trusted_llm=(MANAGED,))
    await server_keys(stores, agent, "gateway", rule=rule)
    await stores.providers.create("inside", f"{MANAGED}/key", None)
    with pytest.raises(BlockedEndpoint, match="LLM provider inside"):
        await server_keys(stores, agent, "inside", rule=rule)


@pytest.mark.parametrize("model", ["vertex_ai/../../key/info?", "a//b", "a b"])
async def test_an_unsafe_judge_model_is_refused(api, model):
    judge = {"provider": "judge", "model": model}
    refused = await api.put("/api/judge-default", json=judge)
    assert refused.status_code == 400, refused.text
    started = await api.post("/api/experiments", json={**RUN, "judge": judge})
    assert started.status_code == 400, started.text


@pytest.mark.parametrize("model", ["vertex_ai/gemini-3.8-flash", "llama3:8b", "claude@20240620"])
async def test_real_judge_model_names_are_accepted(api, model):
    saved = await api.put("/api/judge-default", json={"provider": "judge", "model": model})
    assert saved.status_code == 200, saved.text


async def test_an_agent_saved_with_an_unsafe_project_still_loads(api):
    stores = build_tenant_stores(api._transport.app.state, "default")
    await stores.agents.edit(
        "fake@canonical", settings=AgentSettings(trace_source="phx", project="../../x")
    )
    loaded = await api.get("/api/agents/fake@canonical")
    assert loaded.status_code == 200, loaded.text
    assert loaded.json()["settings"]["project"] == "../../x"


def trace_source(provider: TraceProvider) -> ResolvedTraceSource:
    return ResolvedTraceSource(
        id=1, name="src", provider=provider, url="http://127.0.0.1:9", api_key=SecretStr("pk:sk")
    )


@pytest.mark.parametrize("project", ["../../x", "..%2f..%2fx", "a/b", ".."])
async def test_a_phoenix_project_that_could_leave_its_path_is_refused(project):
    with pytest.raises(UnsafeUrlPart):
        await check_import_target(
            trace_source(TraceProvider.PHOENIX), project, None, page_traces=1, rule=OPEN
        )


@pytest.mark.parametrize("project", ["acme/support", "50% rollout", "a?b#c"])
async def test_a_langfuse_project_is_never_in_a_path_so_any_name_goes(project):
    with pytest.raises(HTTPException, match="did not answer"):
        await check_import_target(
            trace_source(TraceProvider.LANGFUSE), project, None, page_traces=1, rule=OPEN
        )


async def test_a_stored_base_url_that_does_not_parse_leaves_the_list_working(api):
    stores = build_tenant_stores(api._transport.app.state, "default")
    await stores.providers.create("ollama", "localhost:11434", None)
    listed = await api.get("/api/llm-providers")
    assert listed.status_code == 200, listed.text
    row = next(p for p in listed.json() if p["name"] == "ollama")
    assert row["managed"] is False and row["base_url"] == "localhost:11434"


async def test_tenant_clients_get_their_tenants_rule(api):
    state = api._transport.app.state
    state.resolve_allow_private_endpoints = lambda tenant_id: tenant_id == "trusted-tenant"
    default = build_tenant_stores(state, "default").deps.endpoint_rule
    trusted = build_tenant_stores(state, "trusted-tenant").deps.endpoint_rule
    assert default is not None and trusted is not None
    assert await default() == EndpointRule(False, tuple(state.cfg.trusted_endpoints), (MANAGED,))
    assert (await trusted()).allow_private
