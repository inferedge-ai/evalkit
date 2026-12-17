from datetime import UTC, datetime, timedelta

from evalkit.core.traces.auto_agent import (
    build_auto_agent_name,
    detect_preset,
    find_earliest,
    find_root,
    holds_llm_span,
)
from tests.core.traces.test_mapping import raw

NOW = datetime(2026, 12, 17, tzinfo=UTC)


def test_the_name_is_service_and_root_span_name_with_unknown_fallbacks():
    assert (
        build_auto_agent_name(raw({}, name="chat gpt-4o", resource={"service.name": "demo"}))
        == "demo:chat gpt-4o"
    )
    assert build_auto_agent_name(raw({}, name="ChatCompletion")) == "unknown:ChatCompletion"
    default = {"service.name": "unknown_service:python"}
    assert build_auto_agent_name(raw({}, name="x", resource=default)) == "unknown:x"
    assert build_auto_agent_name(raw({}, name="  ", resource={"service.name": "d"})) == "d:unknown"


def test_the_name_never_holds_an_at_sign_or_a_slash_and_fits_the_column():
    spaced = raw({}, name="call@model", resource={"service.name": "me@corp"})
    assert build_auto_agent_name(spaced) == "me_corp:call_model"
    routed = raw({}, name="POST /v1/chat", resource={"service.name": "api"})
    assert build_auto_agent_name(routed) == "api:POST _v1_chat"
    assert len(build_auto_agent_name(raw({}, name="n" * 300))) == 150


def test_the_root_is_the_span_without_a_parent_else_the_earliest():
    child = raw({}, span_id="c" * 16, parent_span_id="r" * 16, start_time=NOW)
    later = raw({}, span_id="d" * 16, parent_span_id="r" * 16, start_time=NOW + timedelta(1))
    root = raw({}, span_id="r" * 16, start_time=NOW + timedelta(2))
    assert find_root([child, root]) is root
    assert find_root([later, child]) is None
    assert find_earliest([later, child]) is child


def test_the_preset_is_openinference_when_a_span_carries_its_attributes():
    assert detect_preset([raw({"gen_ai.operation.name": "chat"})]) == "gen_ai"
    assert detect_preset([raw({}), raw({"openinference.span.kind": "LLM"})]) == "openinference"
    assert detect_preset([raw({"llm.model_name": "m"})]) == "openinference"
    assert detect_preset([raw({})]) == "gen_ai"


def test_a_trace_holds_an_llm_span_when_one_maps_to_llm_under_its_preset():
    http = raw({"http.method": "GET"}, name="GET /health")
    assert not holds_llm_span([http])
    assert holds_llm_span([http, raw({"gen_ai.operation.name": "chat"})])
    assert not holds_llm_span([raw({"gen_ai.operation.name": "embeddings"})])
    assert holds_llm_span([raw({"openinference.span.kind": "LLM"})])
    assert not holds_llm_span([raw({"openinference.span.kind": "CHAIN"})])
