from datetime import UTC, datetime, timedelta

from evalkit.core.traces.auto_agent import (
    build_auto_agent_name,
    find_earliest,
    find_llm_spans,
    is_ai_span,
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


def test_find_earliest_picks_the_span_that_started_first():
    later = raw({}, span_id="d" * 16, start_time=NOW + timedelta(1))
    first = raw({}, span_id="c" * 16, start_time=NOW)
    assert find_earliest([later, first]) is first


def test_the_preset_is_the_first_under_which_a_span_is_an_llm_call():
    http = raw({"http.method": "GET"}, name="GET /health")
    chat = raw({"gen_ai.operation.name": "chat"})
    assert find_llm_spans([http]) is None
    assert find_llm_spans([http, chat]) == ("gen_ai", [chat])
    assert find_llm_spans([raw({"gen_ai.operation.name": "embeddings"})]) is None
    llm = raw({"openinference.span.kind": "LLM"})
    assert find_llm_spans([llm]) == ("openinference", [llm])
    assert find_llm_spans([raw({"openinference.span.kind": "CHAIN"})]) is None
    openllmetry = raw({"gen_ai.operation.name": "chat", "llm.request.type": "chat"})
    assert find_llm_spans([openllmetry]) == ("gen_ai", [openllmetry])


def test_ai_spans_carry_openinference_gen_ai_or_llm_attributes():
    assert is_ai_span(raw({"openinference.span.kind": "RETRIEVER"}))
    assert is_ai_span(raw({"gen_ai.operation.name": "execute_tool"}))
    assert is_ai_span(raw({"llm.request.type": "chat"}))
    assert not is_ai_span(raw({"http.method": "GET", "db.system": "postgresql"}))
    assert not is_ai_span(raw({}, resource={"gen_ai.system": "openai"}))
