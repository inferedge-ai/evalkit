import asyncio
import base64
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx2
import pytest
from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from sqlalchemy import select

from evalkit.api.jobs import app_run_services
from evalkit.contracts.enums import TrajectorySource
from evalkit.core.app_runs import store_app_runs
from evalkit.db.agents import AgentStore
from evalkit.db.models import AgentRun, Evaluation, Span
from tests.api.native_api import api_env, login_as
from tests.api.test_otel import PROTO, bearer
from tests.fake_agents import reference_mapping
from tests.fake_harness import FakeHarness
from tests.identity import seed_agent

JSON = {"content-type": "application/json"}
TRACE = "a" * 32
START = 1_700_000_000_000_000_000
CHAT = {
    "gen_ai.operation.name": "chat",
    "gen_ai.request.model": "gpt-4o",
    "gen_ai.input.messages": json.dumps(
        [{"role": "user", "parts": [{"type": "text", "content": "Capital of France?"}]}]
    ),
    "gen_ai.output.messages": json.dumps(
        [{"role": "assistant", "parts": [{"type": "text", "content": "Paris."}]}]
    ),
    "gen_ai.usage.input_tokens": 12,
    "gen_ai.usage.output_tokens": 3,
}


def otlp_value(value: Any) -> dict:
    if isinstance(value, int):
        return {"intValue": str(value)}
    return {"stringValue": str(value)}


def span(
    *,
    trace: str = TRACE,
    span_id: str = "b" * 16,
    parent: str | None = None,
    name: str = "chat gpt-4o",
    service: str | None = "demo",
    attributes: dict | None = None,
    offset: int = 0,
) -> dict:
    resource = {"service.name": service} if service else {}
    attributes = CHAT if attributes is None else attributes
    return {
        "resource": {
            "attributes": [{"key": k, "value": otlp_value(v)} for k, v in resource.items()]
        },
        "scopeSpans": [
            {
                "spans": [
                    {
                        "traceId": trace,
                        "spanId": span_id,
                        **({"parentSpanId": parent} if parent else {}),
                        "name": name,
                        "kind": 3,
                        "startTimeUnixNano": str(START + offset),
                        "endTimeUnixNano": str(START + offset + 1_000_000_000),
                        "attributes": [
                            {"key": k, "value": otlp_value(v)} for k, v in attributes.items()
                        ],
                    }
                ]
            }
        ],
    }


def batch(*resource_spans: dict) -> bytes:
    return json.dumps({"resourceSpans": list(resource_spans)}).encode()


async def send(client: httpx2.AsyncClient, *resource_spans: dict) -> httpx2.Response:
    return await client.post("/api/otel/v1/traces", content=batch(*resource_spans), headers=JSON)


async def auto_agents(client: httpx2.AsyncClient, workspace: str) -> set[str]:
    listed = (await client.get("/api/agents", params={"workspace": workspace})).json()
    return {a["name"] for a in listed if ":" in a["name"]}


async def stored_sessions(session_factory) -> dict[str, tuple[str, str | None]]:
    async with session_factory() as session:
        rows = await session.execute(
            select(Span.span_id, Span.agent_id, Span.session_id).order_by(Span.span_id)
        )
        return {span_id: (agent_id, session_id) for span_id, agent_id, session_id in rows.all()}


async def agent_id(session_factory, ref: str) -> int:
    return (await AgentStore(session_factory, "default").get(ref)).id


def path(ref: str) -> str:
    return quote(ref, safe="@:")


async def run_pass(api, session_factory, ref: str, after: timedelta = timedelta(minutes=1)):
    api.app.state.cfg.otel.settle_seconds = int(after.total_seconds()) - 30
    agent = await AgentStore(session_factory, "default").get(ref)
    deps = dataclasses.replace(
        app_run_services(api.app.state).deps("default"),
        now=lambda: datetime.now(UTC) + after,
    )
    return await store_app_runs(deps, agent)


async def stored_runs(session_factory) -> list[AgentRun]:
    async with session_factory() as session:
        return list((await session.scalars(select(AgentRun).order_by(AgentRun.id))).all())


@pytest.fixture
async def api(tmp_path, stub_judges, session_factory):
    async with api_env(tmp_path, session_factory, FakeHarness()) as (client, _env):
        await seed_agent(
            session_factory,
            "chat",
            "admin",
            harness_url=None,
            trajectory_source=TrajectorySource.OTEL,
            mapping=reference_mapping(),
        )
        yield client


@pytest.fixture
async def token(api) -> httpx2.AsyncClient:
    minted = (await api.post("/api/workspaces/admin/tracing-tokens", json={"name": "t"})).json()
    client = bearer(api, minted["token"])
    yield client
    await client.aclose()


async def test_an_unnamed_llm_call_gets_an_auto_agent(api, token, session_factory, caplog):
    caplog.set_level("INFO", logger="evalkit.api.otel")
    resp = await send(token, span())
    assert resp.status_code == 200, resp.text
    assert await auto_agents(api, "admin") == {"demo:chat gpt-4o"}
    auto = (await api.get(f"/api/agents/{path('demo:chat gpt-4o@admin')}")).json()
    assert auto["trajectory_source"] == "otel" and auto["workspace_type"] == "personal"
    mappings = (await api.get(f"/api/agents/{path('demo:chat gpt-4o@admin')}/mappings")).json()
    assert [m["status"] for m in mappings] == ["active"]
    assert mappings[0]["document"] == reference_mapping("gen_ai")
    created = [r.getMessage() for r in caplog.records if "auto agent created" in r.getMessage()]
    assert created == ["auto agent created: workspace=admin agent=demo:chat gpt-4o preset=gen_ai"]
    assert (await send(token, span(trace="c" * 32))).status_code == 200
    assert len([r for r in caplog.records if "auto agent created" in r.getMessage()]) == 1


async def test_without_a_service_name_the_agent_is_unknown_and_openinference_is_detected(
    api, token
):
    llm = {"openinference.span.kind": "LLM", "llm.model_name": "gpt-4o"}
    default = span(service="unknown_service:python", name="ChatCompletion", attributes=llm)
    assert (await send(token, default)).status_code == 200
    ref = path("unknown:ChatCompletion@admin")
    mappings = (await api.get(f"/api/agents/{ref}/mappings")).json()
    assert mappings[0]["document"] == reference_mapping("openinference")
    session = (await api.get(f"/api/agents/{ref}/sessions/{TRACE}/trajectory")).json()
    assert session["span_count"] == 1


async def test_a_gen_ai_span_with_llm_attributes_gets_the_gen_ai_preset(api, token):
    openllmetry = {**CHAT, "llm.request.type": "chat"}
    resp = await send(token, span(attributes=openllmetry))
    assert (resp.status_code, resp.json()) == (200, {})
    ref = path("demo:chat gpt-4o@admin")
    mappings = (await api.get(f"/api/agents/{ref}/mappings")).json()
    assert mappings[0]["document"] == reference_mapping("gen_ai")
    session = (await api.get(f"/api/agents/{ref}/sessions/{TRACE}/trajectory")).json()
    assert session["span_count"] == 1


async def test_a_named_llm_call_lands_on_its_agent_and_makes_no_auto_agent(
    api, token, session_factory
):
    llm = {"openinference.span.kind": "LLM", "llm.model_name": "m", "evalkit.agent": "chat"}
    assert (await send(token, span(attributes=llm))).status_code == 200
    assert await auto_agents(api, "admin") == set()
    stored = await stored_sessions(session_factory)
    assert stored["b" * 16] == (await agent_id(session_factory, "chat@admin"), None)


async def test_an_agent_session_behind_an_http_root_keeps_its_session_ids(
    api, token, session_factory
):
    named = {"evalkit.agent": "chat"}
    root = span(span_id="1" * 16, name="POST /chat", attributes=named)
    child = span(
        span_id="2" * 16,
        parent="1" * 16,
        name="llm",
        attributes={**named, "openinference.span.kind": "LLM", "session.id": "s-http"},
        offset=1_000_000,
    )
    grandchild = span(
        span_id="3" * 16,
        parent="2" * 16,
        name="llm",
        attributes={**named, "openinference.span.kind": "LLM"},
        offset=2_000_000,
    )
    assert (await send(token, root, child, grandchild)).status_code == 200
    stored = await stored_sessions(session_factory)
    assert [session for _, session in stored.values()] == [None, "s-http", "s-http"]


async def test_spans_of_a_trace_without_its_root_join_the_agent_holding_the_trace(
    api, token, session_factory
):
    llm = {"openinference.span.kind": "LLM", "evalkit.agent": "chat"}
    root = span(span_id="1" * 16, attributes=llm)
    assert (await send(token, root)).status_code == 200
    tool = span(
        span_id="2" * 16,
        parent="1" * 16,
        name="search",
        attributes={"openinference.span.kind": "TOOL"},
    )
    follow_up = await send(token, tool)
    assert (follow_up.status_code, follow_up.json()) == (200, {})
    http = span(span_id="3" * 16, parent="1" * 16, name="POST /v1/chat", attributes={})
    refused = await send(token, http)
    assert refused.json()["partialSuccess"]["rejectedSpans"] == "1"
    stored = await stored_sessions(session_factory)
    chat = await agent_id(session_factory, "chat@admin")
    assert stored == {"1" * 16: (chat, None), "2" * 16: (chat, None)}
    assert await auto_agents(api, "admin") == set()
    orphan = span(trace="d" * 32, span_id="4" * 16, parent="5" * 16, name="late", attributes={})
    early = span(trace="d" * 32, span_id="6" * 16, parent="5" * 16, name="early", offset=-1_000_000)
    assert (await send(token, orphan, early)).status_code == 200
    assert await auto_agents(api, "admin") == {"demo:early"}


HTTP_ONLY = (
    span(trace="9" * 32, span_id="7" * 16, name="GET /health", attributes={"http.method": "GET"}),
    span(
        trace="9" * 32,
        span_id="8" * 16,
        parent="7" * 16,
        name="SELECT",
        attributes={"db.system": "postgresql"},
        offset=1_000_000,
    ),
)
REFUSED = (
    "2 spans name no agent and are not LLM, agent or RAG spans; name the agent with the "
    "evalkit.agent span or resource attribute, or the X-Evalkit-Agent header, to send them"
)


async def test_an_unnamed_trace_without_an_llm_span_is_refused_through_partial_success(
    api, token, session_factory, caplog
):
    caplog.set_level("INFO", logger="evalkit.api.otel")
    resp = await send(token, *HTTP_ONLY)
    assert resp.status_code == 200
    assert resp.json() == {"partialSuccess": {"rejectedSpans": "2", "errorMessage": REFUSED}}
    assert await auto_agents(api, "admin") == set()
    assert await stored_sessions(session_factory) == {}
    refused = [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if "otel spans refused" in r.getMessage()
    ]
    assert refused == [
        (
            "INFO",
            "otel spans refused: workspace=admin spans=2 reason=no agent and not an ai span",
        )
    ]


def protobuf(*resource_spans: dict) -> bytes:
    payload = json.loads(batch(*resource_spans))
    for resource in payload["resourceSpans"]:
        for one in resource["scopeSpans"][0]["spans"]:
            for key in ("traceId", "spanId", "parentSpanId"):
                if key in one:
                    one[key] = base64.b64encode(bytes.fromhex(one[key])).decode()
    return json_format.ParseDict(payload, ExportTraceServiceRequest()).SerializeToString()


async def test_partial_success_in_a_protobuf_response(api, token, session_factory):
    resp = await token.post("/api/otel/v1/traces", content=protobuf(*HTTP_ONLY), headers=PROTO)
    assert resp.status_code == 200
    answer = ExportTraceServiceResponse.FromString(resp.content)
    assert (answer.partial_success.rejected_spans, answer.partial_success.error_message) == (
        2,
        REFUSED,
    )
    resp = await token.post("/api/otel/v1/traces", content=protobuf(span()), headers=PROTO)
    assert not ExportTraceServiceResponse.FromString(resp.content).HasField("partial_success")
    assert set(await stored_sessions(session_factory)) == {"b" * 16}


async def test_a_mixed_batch_stores_named_and_llm_spans_and_refuses_the_rest(
    api, token, session_factory
):
    named = span(
        trace="5" * 32,
        span_id="5" * 16,
        name="turn",
        attributes={"evalkit.agent": "chat", "openinference.span.kind": "CHAIN"},
    )
    resp = await send(token, named, *HTTP_ONLY, span())
    assert resp.status_code == 200
    assert resp.json()["partialSuccess"]["rejectedSpans"] == "2"
    stored = await stored_sessions(session_factory)
    assert set(stored) == {"5" * 16, "b" * 16}
    assert stored["5" * 16][0] == await agent_id(session_factory, "chat@admin")
    assert stored["b" * 16][0] == await agent_id(session_factory, "demo:chat gpt-4o@admin")
    assert await auto_agents(api, "admin") == {"demo:chat gpt-4o"}


async def test_unnamed_spans_of_a_trace_with_named_spans_in_the_batch_join_that_agent(
    api, token, session_factory
):
    root = span(span_id="1" * 16, name="turn", attributes={"evalkit.agent": "chat"})
    llm = span(span_id="2" * 16, parent="1" * 16, offset=1_000_000)
    http = span(
        span_id="3" * 16, parent="2" * 16, name="POST /v1/chat", attributes={}, offset=2_000_000
    )
    resp = await send(token, llm, http, root)
    assert (resp.status_code, resp.json()) == (200, {})
    chat = await agent_id(session_factory, "chat@admin")
    assert {a for a, _ in (await stored_sessions(session_factory)).values()} == {chat}
    assert len(await stored_sessions(session_factory)) == 3
    assert await auto_agents(api, "admin") == set()


HTTP_ROOT = span(span_id="1" * 16, name="POST /chat", attributes={"http.method": "POST"})


def chat_completion(**overrides) -> dict:
    return span(
        span_id="2" * 16, parent="1" * 16, name="ChatCompletion", offset=1_000_000, **overrides
    )


async def test_an_llm_call_behind_an_http_root_is_one_run_once_the_trace_settles(
    api, token, session_factory, caplog
):
    caplog.set_level("INFO", logger="evalkit.core.app_runs")
    resp = await send(token, chat_completion(), HTTP_ROOT)
    assert resp.json()["partialSuccess"]["rejectedSpans"] == "1"
    stored = await stored_sessions(session_factory)
    assert {span_id: session for span_id, (_, session) in stored.items()} == {"2" * 16: None}
    result = await run_pass(api, session_factory, "demo:ChatCompletion@admin")
    assert result.stored == 1
    stored = await stored_sessions(session_factory)
    assert [session for _, session in stored.values()] == [TRACE]
    [run] = await stored_runs(session_factory)
    assert (run.harness_run_id, run.trajectory_status) == (TRACE, "valid")
    ref = path("demo:ChatCompletion@admin")
    trajectory = (await api.get(f"/api/agents/{ref}/runs/{TRACE}/trajectory")).json()
    assert [s["source"] for s in trajectory["steps"]] == ["user", "agent"]
    assigned = [r.getMessage() for r in caplog.records if "trace sessions" in r.getMessage()]
    assert assigned == ["trace sessions assigned: agent=demo:ChatCompletion@admin traces=1"]


async def test_an_unnamed_http_trace_without_ai_spans_is_refused(api, token, session_factory):
    root = span(span_id="1" * 16, name="GET /users/123", attributes={"http.method": "GET"})
    query = span(
        span_id="2" * 16,
        parent="1" * 16,
        name="SELECT users",
        attributes={"db.system": "postgresql"},
        offset=1_000_000,
    )
    resp = await send(token, root, query)
    assert resp.json()["partialSuccess"]["rejectedSpans"] == "2"
    assert await auto_agents(api, "admin") == set()
    assert await stored_sessions(session_factory) == {}


async def test_a_trace_inside_the_settle_window_waits(api, token, session_factory):
    assert (await send(token, chat_completion(), HTTP_ROOT)).status_code == 200
    api.app.state.cfg.otel.settle_seconds = 3600
    agent = await AgentStore(session_factory, "default").get("demo:ChatCompletion@admin")
    result = await store_app_runs(app_run_services(api.app.state).deps("default"), agent)
    assert result.stored == 0
    assert {s for _, s in (await stored_sessions(session_factory)).values()} == {None}


async def test_a_root_after_its_llm_span_becomes_one_run(api, token, session_factory):
    assert (await send(token, chat_completion())).status_code == 200
    root = span(
        span_id="1" * 16, name="invoke_agent", attributes={"gen_ai.operation.name": "invoke_agent"}
    )
    resp = await send(token, root)
    assert (resp.status_code, resp.json()) == (200, {})
    assert (await run_pass(api, session_factory, "demo:ChatCompletion@admin")).stored == 1
    stored = await stored_sessions(session_factory)
    assert [session for _, session in stored.values()] == [TRACE, TRACE]
    assert len({agent for agent, _ in stored.values()}) == 1


async def test_an_llm_span_whose_parent_never_arrives_becomes_a_run(api, token, session_factory):
    assert (await send(token, chat_completion())).status_code == 200
    assert (await run_pass(api, session_factory, "demo:ChatCompletion@admin")).stored == 1
    assert [s for _, s in (await stored_sessions(session_factory)).values()] == [TRACE]


async def test_a_named_agents_llm_call_behind_an_http_root_becomes_one_run(
    api, token, session_factory
):
    named = {"evalkit.agent": "chat"}
    root = span(span_id="1" * 16, name="POST /chat", attributes=named)
    llm = chat_completion(attributes={**named, "openinference.span.kind": "LLM"})
    assert (await send(token, llm, root)).status_code == 200
    assert (await run_pass(api, session_factory, "chat@admin")).stored == 1
    stored = await stored_sessions(session_factory)
    assert [session for _, session in stored.values()] == [TRACE, TRACE]


async def test_a_health_check_trace_keeps_no_session(api, token, session_factory):
    named = {"evalkit.agent": "chat"}
    root = span(span_id="1" * 16, name="GET /health", attributes=named)
    query = span(
        span_id="2" * 16, parent="1" * 16, name="SELECT", attributes=named, offset=1_000_000
    )
    assert (await send(token, query, root)).status_code == 200
    assert (await run_pass(api, session_factory, "chat@admin")).stored == 0
    stored = await stored_sessions(session_factory)
    assert [session for _, session in stored.values()] == [None, None]


async def test_a_later_session_id_wins_over_the_trace_id(api, token, session_factory):
    named = {"evalkit.agent": "chat"}
    llm = span(
        span_id="4" * 16,
        parent="3" * 16,
        name="chat",
        offset=3_000_000,
        attributes={**named, "openinference.span.kind": "LLM"},
    )
    assert (await send(token, llm)).status_code == 200
    root = span(span_id="1" * 16, name="POST /chat", attributes=named)
    assert (await send(token, root)).status_code == 200
    turn = span(
        span_id="3" * 16,
        parent="1" * 16,
        name="turn",
        offset=2_000_000,
        attributes={**named, "openinference.span.kind": "AGENT", "session.id": "conversation-7"},
    )
    assert (await send(token, turn)).status_code == 200
    await run_pass(api, session_factory, "chat@admin")
    stored = await stored_sessions(session_factory)
    assert stored["3" * 16][1] == "conversation-7"
    assert stored["4" * 16][1] == "conversation-7"
    assert [run.harness_run_id for run in await stored_runs(session_factory)] == ["conversation-7"]


async def test_a_span_after_the_assignment_joins_the_session_and_the_run_is_rebuilt(
    api, token, session_factory
):
    assert (await send(token, chat_completion())).status_code == 200
    ref = "demo:ChatCompletion@admin"
    assert (await run_pass(api, session_factory, ref)).stored == 1
    tool = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "search"}
    late = span(
        span_id="3" * 16, parent="2" * 16, name="execute_tool", attributes=tool, offset=2_000_000
    )
    resp = await send(token, late)
    assert (resp.status_code, resp.json()) == (200, {})
    assert (await stored_sessions(session_factory))["3" * 16][1] == TRACE
    assert (await run_pass(api, session_factory, ref, timedelta(minutes=2))).stored == 1
    assert len(await stored_runs(session_factory)) == 1


async def test_an_agent_session_whose_http_root_comes_later_keeps_its_session_id(
    api, token, session_factory
):
    named = {"evalkit.agent": "chat"}
    agent = span(
        span_id="2" * 16,
        parent="1" * 16,
        name="llm",
        attributes={**named, "openinference.span.kind": "LLM", "session.id": "s-http"},
        offset=1_000_000,
    )
    assert (await send(token, agent)).status_code == 200
    root = span(span_id="1" * 16, name="POST /chat", attributes=named)
    assert (await send(token, root)).status_code == 200
    await run_pass(api, session_factory, "chat@admin")
    stored = await stored_sessions(session_factory)
    assert [session for _, session in stored.values()] == [None, "s-http"]


async def test_an_unnamed_span_never_joins_another_workspaces_agent(api, token, session_factory):
    await seed_agent(
        session_factory,
        "team",
        "canonical",
        harness_url=None,
        trajectory_source=TrajectorySource.OTEL,
        mapping=reference_mapping(),
    )
    minted = await api.post("/api/workspaces/canonical/tracing-tokens", json={"name": "t"})
    shared = bearer(api, minted.json()["token"])
    held = span(span_id="1" * 16, attributes={"evalkit.agent": "team"})
    assert (await send(shared, held)).status_code == 200
    await shared.aclose()
    assert (await send(token, chat_completion())).status_code == 200
    stored = await stored_sessions(session_factory)
    assert stored["1" * 16][0] == await agent_id(session_factory, "team@canonical")
    assert stored["2" * 16][0] == await agent_id(session_factory, "demo:ChatCompletion@admin")


async def test_one_trace_in_a_batch_goes_to_one_auto_agent(api, token, session_factory):
    root = span(span_id="1" * 16)
    tool = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "search"}
    child = span(span_id="2" * 16, parent="1" * 16, name="execute_tool search", attributes=tool)
    assert (await send(token, child, root)).status_code == 200
    stored = await stored_sessions(session_factory)
    auto = await agent_id(session_factory, "demo:chat gpt-4o@admin")
    assert stored == {"1" * 16: (auto, None), "2" * 16: (auto, None)}


async def test_one_endpoint_gets_one_agent_name_however_its_traces_are_batched(api, token):
    agent = {"gen_ai.operation.name": "invoke_agent"}

    def turn(trace: str) -> tuple[dict, dict]:
        root = span(trace=trace, span_id="1" * 16, name="invoke_agent support", attributes=agent)
        llm = span(trace=trace, span_id="2" * 16, parent="1" * 16, offset=1_000_000)
        return root, llm

    whole_root, whole_llm = turn("e" * 32)
    assert (await send(token, whole_root, whole_llm)).json() == {}
    split_root, split_llm = turn("f" * 32)
    assert (await send(token, split_llm)).json() == {}
    assert (await send(token, split_root)).json() == {}
    assert await auto_agents(api, "admin") == {"demo:chat gpt-4o"}


async def test_concurrent_batches_for_one_new_name_make_one_agent(
    api, token, session_factory, caplog
):
    caplog.set_level("INFO", logger="evalkit.api.otel")
    first, second = await asyncio.gather(
        send(token, span(trace="e" * 32)), send(token, span(trace="f" * 32))
    )
    assert (first.status_code, second.status_code) == (200, 200)
    assert await auto_agents(api, "admin") == {"demo:chat gpt-4o"}
    auto = await agent_id(session_factory, "demo:chat gpt-4o@admin")
    assert {a for a, _ in (await stored_sessions(session_factory)).values()} == {auto}
    assert len([r for r in caplog.records if "auto agent created" in r.getMessage()]) == 1


async def test_a_persons_unnamed_llm_call_lands_in_their_personal_workspace(api):
    alice = await login_as(api, "alice", "password")
    assert (await send(alice, span(service="laptop"))).status_code == 200
    assert await auto_agents(api, "alice") == {"laptop:chat gpt-4o"}
    assert await auto_agents(api, "admin") == set()
    await alice.aclose()


BAD_TOOL_CALL_ID = {
    "openinference.span.kind": "LLM",
    "llm.input_messages.0.message.role": "tool",
    "llm.input_messages.0.message.tool_call_id": 7,
}


async def test_int_tool_call_id_on_a_named_llm_span(api, token, session_factory):
    bad = span(
        span_id="1" * 16, name="llm", attributes={"evalkit.agent": "chat", **BAD_TOOL_CALL_ID}
    )
    other = span(
        trace="5" * 32,
        span_id="5" * 16,
        name="turn",
        attributes={"evalkit.agent": "chat", "openinference.span.kind": "CHAIN", "session.id": "s"},
    )
    assert (await send(token, bad, other)).status_code == 200
    assert "5" * 16 in await stored_sessions(session_factory)
    await run_pass(api, session_factory, "chat@admin")
    assert (await stored_sessions(session_factory))["1" * 16][1] == TRACE


async def test_non_string_text_part_on_an_unnamed_gen_ai_span(api, token):
    attrs = {
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": "gpt-4o",
        "gen_ai.input.messages": json.dumps(
            [{"role": "user", "content": [{"type": "text", "text": 1}]}]
        ),
    }
    assert (await send(token, span(attributes=attrs))).status_code == 200
    assert await auto_agents(api, "admin") == {"demo:chat gpt-4o"}


async def test_an_archived_auto_agent_keeps_named_spans_of_the_batch(api, token, session_factory):
    assert (await send(token, span())).status_code == 200
    archived = await api.post(f"/api/agents/{path('demo:chat gpt-4o@admin')}/archive")
    assert archived.status_code == 200
    named = span(
        trace="5" * 32,
        span_id="5" * 16,
        name="turn",
        attributes={"evalkit.agent": "chat", "openinference.span.kind": "CHAIN"},
    )
    resp = await send(token, named, span(trace="c" * 32, span_id="c" * 16))
    assert resp.status_code == 200
    assert resp.json() == {
        "partialSuccess": {
            "rejectedSpans": "1",
            "errorMessage": "1 spans go to the archived agent demo:chat gpt-4o@admin; "
            "restore it to collect them",
        }
    }
    stored = await stored_sessions(session_factory)
    assert "5" * 16 in stored and "c" * 16 not in stored


async def test_a_named_archived_agent_still_refuses_the_batch(api, token):
    assert (await api.post("/api/agents/chat@admin/archive")).status_code == 200
    named = span(attributes={"evalkit.agent": "chat", "openinference.span.kind": "LLM"})
    resp = await send(token, named, span(trace="c" * 32, span_id="c" * 16))
    assert resp.status_code == 409 and "archived" in resp.json()["detail"]


async def test_the_app_run_pass_stores_a_single_llm_call_with_its_gauges(
    api, token, session_factory
):
    assert (await send(token, span())).status_code == 200
    api.app.state.cfg.otel.settle_seconds = 0
    agent = await AgentStore(session_factory, "default").get("demo:chat gpt-4o@admin")
    deps = dataclasses.replace(
        app_run_services(api.app.state).deps("default"),
        now=lambda: datetime.now(UTC) + timedelta(minutes=1),
    )
    result = await store_app_runs(deps, agent)
    assert result.stored == 1
    async with session_factory() as session:
        run = (await session.scalars(select(AgentRun))).one()
        gauges = {
            e.name: e.value
            for e in (
                await session.scalars(select(Evaluation).where(Evaluation.agent_run_id == run.id))
            ).all()
        }
    assert (run.kind, run.harness_run_id, run.status) == ("app", TRACE, "completed")
    assert run.trajectory_status == "valid" and run.answer == "Paris."
    assert gauges["gauge_input_tokens"] == 12 and gauges["gauge_output_tokens"] == 3
    assert gauges["gauge_total_tool_calls"] == 0
    trajectory = (await api.get(f"/api/agents/{path(agent.ref)}/runs/{TRACE}/trajectory")).json()
    assert [s["source"] for s in trajectory["steps"]] == ["user", "agent"]
    assert trajectory["session_id"] == TRACE
