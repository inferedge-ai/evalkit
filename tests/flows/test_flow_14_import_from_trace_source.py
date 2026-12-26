import asyncio
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from cryptography.fernet import Fernet
from respx import MockResponse, Route, Router
from sqlalchemy import func, select

from evalkit.api.access import build_tenant_stores
from evalkit.api.deps import get_allow_private_endpoints, get_config
from evalkit.api.jobs import app_run_services
from evalkit.api.session_pull import ServerSessionPuller
from evalkit.cli.traces_commands import render_check
from evalkit.contracts.settings import AgentSettings
from evalkit.core.app_runs import PassResult, store_app_runs
from evalkit.core.endpoints import BlockedEndpoint
from evalkit.core.traces.session_import import SessionPullFailed
from evalkit.db.crypto import SecretBox
from evalkit.db.models import Span
from tests.api.native_api import login_as
from tests.core.traces.test_phoenix_source import phoenix_span, phoenix_trace
from tests.fake_agents import reference_mapping
from tests.flows.helpers_12_17 import DEV, flow_api

PHOENIX = "https://phoenix.example.com"
TRACES = f"{PHOENIX}/v1/projects/research-agent/traces"
SPANS = f"{PHOENIX}/v1/projects/research-agent/spans"
PROJECT = f"{PHOENIX}/v1/projects/research-agent"
AGENT = f"deployed@{DEV}"
NO_SESSION = 7


def serve_spans(router: Router) -> Route:
    def spans(request: httpx2.Request) -> MockResponse:
        ids = [int(tid, 16) for tid in request.url.params.get_list("trace_id")]
        data = [phoenix_span(n, None if n == NO_SESSION else f"sess-{n}") for n in ids]
        return MockResponse(200, json={"data": data})

    return router.get(SPANS).mock(side_effect=spans)


@pytest.fixture
async def api(tmp_path, session_factory, stub_judges):
    async with flow_api(tmp_path, session_factory) as (client, _env):
        client.app.state.box = SecretBox(Fernet.generate_key().decode())
        source = {"name": "phx", "provider": "phoenix", "url": PHOENIX, "api_key": "pk"}
        assert (await client.post("/api/trace-sources", json=source)).status_code == 200
        created = await client.post(
            "/api/agents",
            json={
                "workspace": DEV,
                "name": "deployed",
                "trajectory_source": "otel",
                "mapping": reference_mapping(),
            },
        )
        assert created.status_code == 200, created.text
        yield client


def body(session_id: str = "sess-9") -> dict:
    return {"session_id": session_id}


async def link_source(api, source: str = "phx", agent: str = AGENT) -> None:
    stores = build_tenant_stores(api.app.state, "default")
    await stores.agents.edit(
        agent, settings=AgentSettings(trace_source=source, project="research-agent")
    )


async def span_rows(api) -> list[tuple[str, int | None]]:
    async with api.app.state.session_factory() as session:
        rows = await session.execute(select(Span.session_id, Span.external_trace_source_id))
        return [tuple(r) for r in rows.all()]


async def test_flow_14_import_tags_spans_is_idempotent_and_checks(httpx2_mock, api):
    route = httpx2_mock.get(TRACES).mock(
        return_value=MockResponse(200, json={"data": [phoenix_trace(9)]})
    )
    serve_spans(httpx2_mock)
    await link_source(api)
    first = await api.post(f"/api/agents/{AGENT}/sessions/import", json=body())
    assert first.status_code == 200 and first.json() == {"imported": 1}
    assert route.calls[0].request.headers["authorization"] == "Bearer pk"
    again = await api.post(f"/api/agents/{AGENT}/sessions/import", json=body())
    assert again.json() == {"imported": 1}
    sources = (await api.get("/api/trace-sources")).json()
    assert [(s["name"], s["provider"]) for s in sources] == [("phx", "phoenix")]
    assert "pk" not in str(sources)
    rows = await span_rows(api)
    assert rows == [("sess-9", sources[0]["id"])]
    session = (
        await api.get(f"/api/agents/{AGENT}/sessions/sess-9/trajectory", params={"esf": "true"})
    ).json()
    lines, _ = render_check(session)
    assert [line.split()[1] for line in lines] == [
        "session",
        "root",
        "mapping",
        "llm",
        "tools",
        "unmapped",
        "trajectory",
    ]
    async with api.app.state.session_factory() as s:
        assert await s.scalar(select(func.count()).select_from(Span)) == 1


async def test_flow_14_session_id_comes_from_the_mapping_else_the_command_line(httpx2_mock, api):
    httpx2_mock.get(TRACES).mock(
        side_effect=[
            MockResponse(200, json={"data": [phoenix_trace(9)]}),
            MockResponse(200, json={"data": [phoenix_trace(NO_SESSION)]}),
        ]
    )
    serve_spans(httpx2_mock)
    await link_source(api)
    await api.post(f"/api/agents/{AGENT}/sessions/import", json=body("given-1"))
    await api.post(f"/api/agents/{AGENT}/sessions/import", json=body("given-2"))
    assert sorted(r[0] for r in await span_rows(api)) == ["given-2", "sess-9"]


async def test_flow_14_errors(httpx2_mock, api):
    await link_source(api, "x")
    unknown_source = await api.post(f"/api/agents/{AGENT}/sessions/import", json=body())
    assert unknown_source.status_code == 404
    assert unknown_source.json()["detail"] == (
        "trace source x not found; evalkit trace-sources list shows the registered ones"
    )
    await link_source(api)
    unknown_agent = await api.post(f"/api/agents/ghost@{DEV}/sessions/import", json=body())
    assert unknown_agent.status_code == 404
    named = await api.post(f"/api/agents/{AGENT}/sessions/import", json={**body(), "source": "phx"})
    assert named.status_code == 422
    httpx2_mock.get(TRACES).mock(return_value=MockResponse(500))
    down = await api.post(f"/api/agents/{AGENT}/sessions/import", json=body())
    assert down.status_code == 502 and down.json()["detail"].startswith("phx: ")
    httpx2_mock.get(TRACES).mock(return_value=MockResponse(200, json={"data": []}))
    empty = await api.post(f"/api/agents/{AGENT}/sessions/import", json=body("none"))
    assert empty.json() == {"imported": 0}
    session = (
        await api.get(f"/api/agents/{AGENT}/sessions/none/trajectory", params={"esf": "true"})
    ).json()
    _, ok = render_check(session)
    assert ok is False
    akshat = await login_as(api, "akshat", "password")
    await akshat.post(
        "/api/agents",
        json={
            "workspace": "akshat",
            "name": "traced",
            "trajectory_source": "otel",
            "mapping": reference_mapping(),
        },
    )
    assert (
        await api.post("/api/agents/traced@akshat/sessions/import", json=body())
    ).status_code == 403
    await akshat.aclose()


def trace_page(starts: list[int], cursor: str | None = None) -> dict:
    data = [phoenix_trace(n, f"2026-10-01T{n:02d}:00:00+00:00") for n in starts]
    return {"data": data, **({"next_cursor": cursor} if cursor else {})}


RANGE = {
    "since": "2026-10-01T00:00:00Z",
    "until": "2026-10-02T00:00:00Z",
}


async def settled(api, import_id: int) -> dict:
    for _ in range(500):
        view = (await api.get(f"/api/agents/{AGENT}/imports/{import_id}")).json()
        if view["status"] not in ("running", "stopping"):
            return view
        await asyncio.sleep(0.01)
    raise AssertionError(f"import {import_id} still {view['status']}")


async def test_flow_14_range_import_runs_to_done(httpx2_mock, api):
    serve_spans(httpx2_mock)
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    await link_source(api)
    route = httpx2_mock.get(TRACES).mock(
        side_effect=[
            MockResponse(200, json=trace_page([1, 2], cursor="c2")),
            MockResponse(200, json=trace_page([3])),
        ]
    )
    started = await api.post(f"/api/agents/{AGENT}/imports", json=RANGE)
    assert started.status_code == 202, started.text
    assert started.json()["status"] == "running"
    view = await settled(api, started.json()["id"])
    assert view["status"] == "done" and view["error"] is None
    assert (view["traces"], view["spans"], view["sample_session"]) == (3, 3, "sess-3")
    assert view["resume_from"] == "2026-10-01T03:00:00Z"
    assert view["agent"] == AGENT and view["source"] == "phx" and view["created_by"] == "admin"
    params = route.calls[0].request.url.params
    assert (params["start_time"], params["end_time"]) == (
        "2026-10-01T00:00:00+00:00",
        "2026-10-02T00:00:00+00:00",
    )
    assert params["limit"] == "25"
    rows = await span_rows(api)
    assert sorted(r[0] for r in rows) == ["sess-1", "sess-2", "sess-3"]
    assert {r[1] for r in rows} == {(await api.get("/api/trace-sources")).json()[0]["id"]}
    listed = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert [i["id"] for i in listed] == [view["id"]]


async def test_flow_14_stop_then_continue_from_resume_from(httpx2_mock, api):
    serve_spans(httpx2_mock)
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    await link_source(api)
    reached, release = asyncio.Event(), asyncio.Event()

    async def held(request):
        reached.set()
        await release.wait()
        return MockResponse(200, json=trace_page([2], cursor="c3"))

    route = httpx2_mock.get(TRACES).mock(
        side_effect=[
            MockResponse(200, json=trace_page([1], cursor="c2")),
            held,
            MockResponse(200, json=trace_page([2, 5])),
        ]
    )
    import_id = (await api.post(f"/api/agents/{AGENT}/imports", json=RANGE)).json()["id"]
    await asyncio.wait_for(reached.wait(), 5)
    stopping = await api.post(f"/api/agents/{AGENT}/imports/{import_id}/stop")
    assert stopping.json()["status"] == "stopping"
    again = await api.post(f"/api/agents/{AGENT}/imports/{import_id}/stop")
    assert again.status_code == 409
    release.set()
    view = await settled(api, import_id)
    assert (view["status"], view["traces"]) == ("stopped", 2)
    assert view["resume_from"] == "2026-10-01T02:00:00Z"
    continued = await api.post(f"/api/agents/{AGENT}/imports/{import_id}/continue")
    assert continued.json()["status"] == "running"
    view = await settled(api, import_id)
    assert (view["status"], view["traces"], view["spans"]) == ("done", 3, 3)
    assert route.calls[2].request.url.params["start_time"] == "2026-10-01T02:00:00+00:00"


async def test_flow_14_failed_import_records_the_error(httpx2_mock, api):
    serve_spans(httpx2_mock)
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    await link_source(api)
    httpx2_mock.get(TRACES).mock(return_value=MockResponse(500))
    import_id = (await api.post(f"/api/agents/{AGENT}/imports", json=RANGE)).json()["id"]
    view = await settled(api, import_id)
    assert view["status"] == "failed" and view["error"].startswith("HTTPStatusError")
    httpx2_mock.get(TRACES).mock(return_value=MockResponse(200, json=trace_page([4])))
    assert (await api.post(f"/api/agents/{AGENT}/imports/{import_id}/continue")).status_code == 200
    assert (await settled(api, import_id))["status"] == "done"


async def test_flow_14_range_import_rules(httpx2_mock, api):
    serve_spans(httpx2_mock)
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    await link_source(api)
    url = f"/api/agents/{AGENT}/imports"
    backwards = {**RANGE, "since": RANGE["until"], "until": RANGE["since"]}
    assert (await api.post(url, json=backwards)).status_code == 422
    naive = {**RANGE, "since": "2026-10-01T00:00:00"}
    assert (await api.post(url, json=naive)).status_code == 422
    assert (await api.post(url, json={**RANGE, "source": "phx"})).status_code == 422
    alice = await login_as(api, "alice", "password")
    assert (await alice.post(url, json=RANGE)).status_code == 403
    await alice.aclose()
    release = asyncio.Event()

    async def held(request):
        await release.wait()
        return MockResponse(200, json=trace_page([1]))

    httpx2_mock.get(TRACES).mock(side_effect=held)
    first = (await api.post(url, json=RANGE)).json()["id"]
    second = await api.post(url, json=RANGE)
    assert second.status_code == 409 and f"import {first} is already running" in second.text
    release.set()
    await settled(api, first)
    no_session = {"schema_version": "1"}
    pushed = (await api.put(f"/api/agents/{AGENT}/mappings/draft", json=no_session)).json()
    await api.post(f"/api/agents/{AGENT}/mappings/{pushed['version']}/activate")
    refused = await api.post(url, json=RANGE)
    assert refused.status_code == 409 and "session_id" in refused.json()["detail"]
    atif = await api.post("/api/agents", json={"workspace": DEV, "name": "harnessed"})
    assert atif.status_code == 200, atif.text
    for path, payload in (
        (f"/api/agents/harnessed@{DEV}/imports", RANGE),
        (f"/api/agents/harnessed@{DEV}/sessions/import", body()),
    ):
        wrong_kind = await api.post(path, json=payload)
        assert wrong_kind.status_code == 400 and "only OTel agents" in wrong_kind.json()["detail"]


async def test_flow_14_private_source_urls_are_refused_unless_allowed(api):
    metadata = {"name": "meta", "provider": "phoenix", "url": "http://169.254.169.254/"}
    local = {"url": "http://127.0.0.1:6006"}
    api.app.state.cfg.allow_private_endpoints = False
    created = await api.post("/api/trace-sources", json=metadata)
    assert created.status_code == 400 and "allow_private_endpoints" in created.json()["detail"]
    moved = await api.patch("/api/trace-sources/phx", json=local)
    assert moved.status_code == 400 and "allow_private_endpoints" in moved.json()["detail"]
    for bad_url in ("http://[::1", "http://a..b.com/"):
        malformed = await api.post("/api/trace-sources", json={**metadata, "url": bad_url})
        assert malformed.status_code == 400 and bad_url in malformed.json()["detail"]
    sources = (await api.get("/api/trace-sources")).json()
    assert [(s["name"], s["url"]) for s in sources] == [("phx", PHOENIX)]
    api.app.state.cfg.allow_private_endpoints = True
    assert (await api.post("/api/trace-sources", json=metadata)).status_code == 200
    assert (await api.patch("/api/trace-sources/phx", json=local)).json()["url"] == local["url"]


async def test_flow_14_imports_refuse_a_stored_private_url(httpx2_mock, api):
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    await link_source(api)
    httpx2_mock.get(TRACES).mock(return_value=MockResponse(500))
    import_id = (await api.post(f"/api/agents/{AGENT}/imports", json=RANGE)).json()["id"]
    assert (await settled(api, import_id))["status"] == "failed"
    await api.patch("/api/trace-sources/phx", json={"url": "http://127.0.0.1:6006"})
    paths = (
        (f"/api/agents/{AGENT}/sessions/import", body()),
        (f"/api/agents/{AGENT}/imports", RANGE),
        (f"/api/agents/{AGENT}/imports/{import_id}/continue", None),
    )
    api.app.state.cfg.allow_private_endpoints = False
    for path, payload in paths:
        refused = await api.post(path, json=payload)
        assert refused.status_code == 400 and "allow_private_endpoints" in refused.json()["detail"]
    refusing = api.app.state.cfg.model_copy()
    api.app.state.cfg.allow_private_endpoints = True
    for dependency, override in (
        (get_config, lambda: refusing),
        (get_allow_private_endpoints, lambda: False),
    ):
        api.app.dependency_overrides = {dependency: override}
        for path, payload in paths:
            refused = await api.post(path, json=payload)
            detail = refused.json()["detail"]
            assert refused.status_code == 400 and "allow_private_endpoints" in detail
    imports = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert [(i["id"], i["status"]) for i in imports] == [(import_id, "failed")]


SETTINGS = {"trace_source": "phx", "project": "research-agent"}


async def test_flow_14_agent_settings_name_a_checked_source_and_default_imports(httpx2_mock, api):
    httpx2_mock.get(TRACES).mock(return_value=MockResponse(200, json={"data": [phoenix_trace(9)]}))
    serve_spans(httpx2_mock)
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    none = await api.post(f"/api/agents/{AGENT}/sessions/import", json={"session_id": "sess-9"})
    assert none.status_code == 400
    assert none.json()["detail"] == (
        f"agent {AGENT} has no trace source; set its trace source and project first: "
        f"evalkit agents edit {AGENT} --trace-source <name> --project <project>"
    )
    saved = await api.patch(f"/api/agents/{AGENT}", json={"settings": SETTINGS})
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["trace_source"] == "phx"
    assert saved.json()["settings"]["import_wait_seconds"] == 120
    imported = await api.post(f"/api/agents/{AGENT}/sessions/import", json={"session_id": "sess-9"})
    assert imported.status_code == 200 and imported.json() == {"imported": 1}


async def test_flow_14_agent_settings_refuse_a_bad_source(httpx2_mock, api):
    unknown = await api.patch(
        f"/api/agents/{AGENT}", json={"settings": {**SETTINGS, "trace_source": "nope"}}
    )
    assert unknown.status_code == 404
    assert "trace source nope not found" in unknown.json()["detail"]
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(404))
    wrong = await api.patch(f"/api/agents/{AGENT}", json={"settings": SETTINGS})
    assert wrong.status_code == 400
    assert wrong.json()["detail"] == (
        "project research-agent not found in trace source phx (provider phoenix); "
        "check the name in its UI"
    )
    httpx2_mock.get(PROJECT).mock(side_effect=httpx2.ConnectError("refused"))
    down = await api.patch(f"/api/agents/{AGENT}", json={"settings": SETTINGS})
    assert down.status_code == 502
    assert down.json()["detail"].startswith(f"trace source phx at {PHOENIX} did not answer")
    lone = await api.patch(f"/api/agents/{AGENT}", json={"settings": {"trace_source": "phx"}})
    assert lone.status_code == 422
    atif = await api.post(
        "/api/agents", json={"workspace": DEV, "name": "plain", "settings": SETTINGS}
    )
    assert atif.status_code == 400
    assert "only an OTel agent" in atif.json()["detail"]


async def test_flow_14_unrelated_edits_skip_the_store_and_atif_drops_the_source(httpx2_mock, api):
    project = httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    saved = await api.patch(f"/api/agents/{AGENT}", json={"settings": SETTINGS})
    assert saved.status_code == 200 and project.call_count == 1
    project.mock(side_effect=httpx2.ConnectError("refused"))
    settings = {**saved.json()["settings"], "poll_interval_seconds": 3}
    unrelated = await api.patch(f"/api/agents/{AGENT}", json={"settings": settings})
    assert unrelated.status_code == 200, unrelated.text
    atif = await api.patch(f"/api/agents/{AGENT}", json={"trajectory_source": "atif"})
    assert atif.status_code == 400 and "only an OTel agent" in atif.json()["detail"]


async def test_flow_14_server_puller_pulls_only_for_an_agent_with_a_source(httpx2_mock, api):
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    traces = httpx2_mock.get(TRACES).mock(
        return_value=MockResponse(200, json={"data": [phoenix_trace(9)]})
    )
    serve_spans(httpx2_mock)
    stores = build_tenant_stores(api.app.state, "default")
    puller = ServerSessionPuller(stores.agents, stores.sources, stores.mappings, stores.spans, 25)
    await puller(AGENT, "sess-9")
    assert traces.call_count == 0
    assert (await api.patch(f"/api/agents/{AGENT}", json={"settings": SETTINGS})).status_code == 200
    await puller(AGENT, "sess-9")
    assert traces.call_count == 1 and [r[0] for r in await span_rows(api)] == ["sess-9"]
    traces.mock(side_effect=httpx2.ConnectError("refused"))
    with pytest.raises(SessionPullFailed, match="trace source phx"):
        await puller(AGENT, "sess-9")
    await stores.sources.archive("phx")
    with pytest.raises(SessionPullFailed, match="trace source phx not found"):
        await puller(AGENT, "sess-9")


async def test_flow_14_anyone_who_may_run_the_agent_pulls_from_its_own_source(httpx2_mock, api):
    httpx2_mock.get(TRACES).mock(return_value=MockResponse(200, json={"data": [phoenix_trace(9)]}))
    serve_spans(httpx2_mock)
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(200, json={"data": {}}))
    assert (await api.patch(f"/api/agents/{AGENT}", json={"settings": SETTINGS})).status_code == 200
    alice = await login_as(api, "alice", "password")
    own = await alice.post(f"/api/agents/{AGENT}/sessions/import", json={"session_id": "sess-9"})
    assert own.status_code == 200, own.text
    named = await alice.post(
        f"/api/agents/{AGENT}/sessions/import", json={**body(), "source": "phx"}
    )
    assert named.status_code == 422


async def test_flow_14_a_refused_key_names_the_fix(httpx2_mock, api):
    httpx2_mock.get(PROJECT).mock(return_value=MockResponse(401))
    refused = await api.patch(f"/api/agents/{AGENT}", json={"settings": SETTINGS})
    assert refused.status_code == 400
    assert refused.json()["detail"] == (
        "trace source phx refused its API key (401); an admin sets a new one with "
        "evalkit trace-sources edit phx --api-key-env <VAR>"
    )


async def scheduled_pass(api) -> PassResult:
    services = app_run_services(api.app.state)
    stores = build_tenant_stores(api.app.state, "default")
    agent = await stores.agents.get(AGENT)
    return await store_app_runs(services.deps("default"), agent)


async def test_flow_14_a_scheduled_pass_refuses_a_private_trace_source_for_its_tenant(
    httpx2_mock, api
):
    await link_source(api)
    await api.patch("/api/trace-sources/phx", json={"url": "http://127.0.0.1:6006"})
    api.app.state.resolve_allow_private_endpoints = lambda tenant_id: tenant_id != "default"
    with pytest.raises(BlockedEndpoint, match="not a public address"):
        await scheduled_pass(api)
    assert (await api.get(f"/api/agents/{AGENT}/imports")).json() == []


def recent_page(numbers: list[int]) -> dict:
    now = datetime.now(UTC)
    return {"data": [phoenix_trace(n, (now - timedelta(minutes=n)).isoformat()) for n in numbers]}


async def test_flow_14_a_scheduled_pass_imports_new_traces_then_stores_their_sessions(
    httpx2_mock, api
):
    serve_spans(httpx2_mock)
    await link_source(api)
    route = httpx2_mock.get(TRACES).mock(
        side_effect=[
            MockResponse(200, json=recent_page([1, 2])),
            MockResponse(200, json=recent_page([1, 2, 3])),
        ]
    )
    first = await scheduled_pass(api)
    [imported] = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert (imported["status"], imported["created_by"], imported["traces"]) == ("done", None, 2)
    first_span = datetime.fromisoformat(imported["until"]) - datetime.fromisoformat(
        imported["since"]
    )
    assert first_span == timedelta(hours=6)
    assert (first.stored, first.waiting) == (0, 2)
    api.app.state.cfg.otel.settle_seconds = -60
    stores = build_tenant_stores(api.app.state, "default")
    await stores.agents.edit(
        AGENT,
        settings=AgentSettings(
            trace_source="phx", project="research-agent", import_settle_seconds=0
        ),
    )
    second = await scheduled_pass(api)
    assert second.stored == 2
    newer, older = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert newer["traces"] == 3 and newer["created_by"] is None
    overlap = datetime.fromisoformat(older["until"]) - datetime.fromisoformat(newer["since"])
    assert overlap == timedelta(minutes=15)
    assert route.call_count == 2
    runs = (await api.get(f"/api/agents/{AGENT}/runs", params={"source": "app"})).json()["runs"]
    assert {r["run_id"]: r["stored"] for r in runs} == {
        "sess-1": True,
        "sess-2": True,
        "sess-3": False,
    }


def build_never_answer(waiting: asyncio.Event):
    async def never_answer(request):
        waiting.set()
        await asyncio.sleep(3600)

    return never_answer


async def cut_off_pass(api, waiting: asyncio.Event) -> None:
    waiting.clear()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(None) as deadline:
            pass_ = asyncio.create_task(scheduled_pass(api))
            await waiting.wait()
            deadline.reschedule(asyncio.get_running_loop().time())
            await pass_


async def test_flow_14_a_scheduled_import_cut_off_by_the_pass_budget_continues_where_it_stopped(
    httpx2_mock, api
):
    serve_spans(httpx2_mock)
    await link_source(api)
    waiting = asyncio.Event()
    never_answer = build_never_answer(waiting)
    route = httpx2_mock.get(TRACES).mock(
        side_effect=[
            MockResponse(200, json=trace_page([1], cursor="c2")),
            never_answer,
            MockResponse(200, json=trace_page([1, 2], cursor="c3")),
            never_answer,
            MockResponse(200, json=trace_page([2, 3])),
        ]
    )
    await cut_off_pass(api, waiting)
    [first] = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert (first["status"], first["traces"]) == ("failed", 1)
    assert first["resume_from"] == "2026-10-01T01:00:00Z"
    await cut_off_pass(api, waiting)
    [second] = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert (second["id"], second["status"], second["traces"]) == (first["id"], "failed", 2)
    assert second["resume_from"] == "2026-10-01T02:00:00Z"
    await scheduled_pass(api)
    [done] = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert (done["id"], done["status"], done["traces"]) == (first["id"], "done", 3)
    assert (done["since"], done["until"]) == (first["since"], first["until"])
    starts = [call.request.url.params["start_time"] for call in route.calls]
    assert starts[1:] == ["2026-10-01T01:00:00+00:00", "2026-10-01T02:00:00+00:00"]
    async with api.app.state.session_factory() as s:
        sessions = set((await s.scalars(select(Span.session_id))).all())
    assert sessions == {"sess-1", "sess-2", "sess-3"}


async def test_flow_14_a_scheduled_import_that_failed_starts_again_from_its_own_start(
    httpx2_mock, api
):
    serve_spans(httpx2_mock)
    await link_source(api)
    httpx2_mock.get(TRACES).mock(
        side_effect=[
            MockResponse(200, json=trace_page([1], cursor="c2")),
            MockResponse(500),
            MockResponse(200, json=trace_page([1, 2])),
        ]
    )
    with pytest.raises(httpx2.HTTPStatusError):
        await scheduled_pass(api)
    [failed] = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert failed["status"] == "failed" and failed["error"].startswith("HTTPStatusError")
    await scheduled_pass(api)
    newer, older = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert older["id"] == failed["id"] and newer["id"] != failed["id"]
    assert (newer["status"], newer["since"], newer["traces"]) == ("done", failed["since"], 2)


async def test_flow_14_a_scheduled_pass_starts_no_import_while_one_is_running(httpx2_mock, api):
    await link_source(api)
    stores = build_tenant_stores(api.app.state, "default")
    agent = await stores.agents.get(AGENT)
    source = await stores.sources.resolve("phx")
    now = datetime.now(UTC)
    await stores.imports.create(
        agent.id, source.id, "research-agent", None, now - timedelta(hours=1), now, None, "pod:a"
    )
    await scheduled_pass(api)
    assert httpx2_mock.calls.call_count == 0
    assert len((await api.get(f"/api/agents/{AGENT}/imports")).json()) == 1


async def test_flow_14_a_trace_source_that_is_down_fails_the_pass_and_records_the_import(
    httpx2_mock, api
):
    await link_source(api)
    httpx2_mock.get(TRACES).mock(return_value=MockResponse(500, json={"detail": "down"}))
    with pytest.raises(httpx2.HTTPError):
        await scheduled_pass(api)
    [failed] = (await api.get(f"/api/agents/{AGENT}/imports")).json()
    assert failed["status"] == "failed" and failed["error"]
