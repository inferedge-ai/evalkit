from evalkit.core.traces.trace_session import find_llm_traces, group_by_trace
from tests.core.traces.test_mapping import raw
from tests.fake_agents import REFERENCE

GEN_AI = REFERENCE["gen_ai"]
CHAT = {"gen_ai.operation.name": "chat"}


def test_a_trace_is_an_llm_trace_when_any_span_maps_to_kind_llm():
    http = raw({"http.method": "POST"}, trace_id="a" * 32, name="POST /chat")
    llm = raw(CHAT, trace_id="a" * 32, span_id="c" * 16, parent_span_id="s" * 16)
    health = raw({"http.method": "GET"}, trace_id="b" * 32, name="GET /health")
    assert find_llm_traces([http, llm, health], GEN_AI) == ["a" * 32]
    assert find_llm_traces([llm], None) == []
    sdk_root = raw({"evalkit.sdk_root": True, "openinference.span.kind": "CHAIN"})
    assert find_llm_traces([sdk_root], GEN_AI) == []


def test_group_by_trace_keeps_the_order_of_spans():
    first, second = raw({}, trace_id="a" * 32), raw({}, trace_id="a" * 32, span_id="c" * 16)
    assert group_by_trace([first, second]) == {"a" * 32: [first, second]}
