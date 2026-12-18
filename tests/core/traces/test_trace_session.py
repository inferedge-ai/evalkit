from evalkit.core.traces.trace_session import (
    NO_FACTS,
    TraceFacts,
    set_mapping_hints,
    set_trace_sessions,
    summarize_trace,
)
from tests.core.traces.test_mapping import raw
from tests.fake_agents import REFERENCE

GEN_AI = REFERENCE["gen_ai"]
TRACE = "t" * 32
CHAT = {"gen_ai.operation.name": "chat", "gen_ai.request.model": "gpt-4o"}


def http_root():
    return raw({"http.method": "POST"}, span_id="r" * 16, name="POST /chat")


def child(attributes, span_id="c" * 16, parent="r" * 16):
    return raw(attributes, span_id=span_id, parent_span_id=parent, name="ChatCompletion")


def hints(spans, stored=None) -> list[str | None]:
    set_mapping_hints(spans, GEN_AI)
    set_trace_sessions(spans, GEN_AI, stored or {})
    return [s.session_id_hint for s in spans]


def test_a_trace_with_its_root_an_llm_span_and_no_session_takes_its_trace_id():
    assert hints([http_root(), child(CHAT)]) == [TRACE, None]
    assert hints([raw(CHAT)]) == [TRACE]


def test_traces_without_an_llm_span_or_with_a_session_keep_their_hints():
    assert hints([http_root(), child({"db.system": "postgresql"})]) == [None, None]
    with_session = child({**CHAT, "gen_ai.conversation.id": "s1"})
    assert hints([http_root(), with_session]) == [None, "s1"]
    sdk_root = raw({"evalkit.sdk_root": True, "session.id": "run-1"}, span_id="r" * 16)
    assert hints([sdk_root, child(CHAT)]) == ["run-1", None]


def test_stored_spans_of_the_trace_decide_when_the_batch_cannot():
    assert hints([http_root()], {TRACE: TraceFacts(has_session=False, has_llm=True)}) == [TRACE]
    assert hints([http_root(), child(CHAT)], {TRACE: TraceFacts(True, False)}) == [None, None]
    assert hints([http_root()], {TRACE: NO_FACTS}) == [None]


def test_a_root_must_be_in_the_batch():
    assert hints([child(CHAT)], {TRACE: TraceFacts(False, True)}) == [None]


def test_set_mapping_hints_names_the_traces_the_batch_cannot_decide():
    assert set_mapping_hints([http_root(), child(CHAT)], GEN_AI) == [TRACE]
    assert set_mapping_hints([child(CHAT)], GEN_AI) == []
    assert set_mapping_hints([raw({"gen_ai.conversation.id": "s1"})], GEN_AI) == []


def test_summarize_trace_reads_stored_sessions_and_llm_spans():
    assert summarize_trace([(None, child(CHAT))], GEN_AI) == TraceFacts(False, True)
    assert summarize_trace([("s1", child({}))], GEN_AI) == TraceFacts(True, False)
    assert summarize_trace([], GEN_AI) == NO_FACTS
