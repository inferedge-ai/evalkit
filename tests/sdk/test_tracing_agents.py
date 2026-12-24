import logging
import threading

import pytest
from opentelemetry import context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from evalkit.credentials import MissingCredential
from evalkit.sdk import tracing

ENVS = (
    tracing.OTEL_TOKEN_ENV,
    tracing.SERVER_URL_ENV,
    tracing.OTLP_ENDPOINT_ENV,
    tracing.OTLP_TRACES_ENDPOINT_ENV,
    *tracing.OTLP_HEADERS_ENVS,
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENVS:
        monkeypatch.delenv(name, raising=False)


def recorded_agents() -> list[str | None]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(tracing.EvalkitSpanProcessor(exporter))
    tracer = provider.get_tracer("t")
    with tracer.start_as_current_span("untagged"):
        pass
    with tracing.agent("billing-bot"):
        with tracer.start_as_current_span("billing"):
            with tracing.agent("support-bot"):
                with tracer.start_as_current_span("support"):
                    pass
        with tracer.start_as_current_span("billing-again"):
            pass
    provider.force_flush()
    return [(s.attributes or {}).get("evalkit.agent") for s in exporter.get_finished_spans()]


def test_agent_blocks_tag_spans_and_nest():
    assert recorded_agents() == [None, "support-bot", "billing-bot", "billing-bot"]


def test_without_an_agent_untagged_spans_are_exported_with_no_warning(monkeypatch, caplog):
    monkeypatch.setenv(tracing.OTEL_TOKEN_ENV, "ekt_x")
    monkeypatch.setenv(tracing.SERVER_URL_ENV, "https://evalkit.example")
    caplog.set_level(logging.WARNING)
    exporter = InMemorySpanExporter()
    processor = tracing.processor()
    processor.batch.shutdown()
    processor.batch = SimpleSpanProcessor(exporter)
    provider = TracerProvider()
    provider.add_span_processor(processor)
    with provider.get_tracer("t").start_as_current_span("chat gpt-4o"):
        pass
    assert [s.name for s in exporter.get_finished_spans()] == ["chat gpt-4o"]
    assert caplog.records == []


def test_a_span_takes_its_parent_spans_agent_across_threads():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(tracing.EvalkitSpanProcessor(exporter))
    tracer = provider.get_tracer("t")

    def work(ctx):
        token = context.attach(ctx)
        with tracer.start_as_current_span("in-thread"):
            pass
        context.detach(token)

    with tracing.agent("support-bot"):
        with tracer.start_as_current_span("request"):
            thread = threading.Thread(target=work, args=(context.get_current(),))
    thread.start()
    thread.join()
    provider.force_flush()
    names = {
        s.name: (s.attributes or {}).get("evalkit.agent") for s in exporter.get_finished_spans()
    }
    assert names == {"request": "support-bot", "in-thread": "support-bot"}


def test_standard_otel_variables_give_the_destination(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://evalkit.example/api/otel/")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer%20ekt_abc")
    assert tracing.resolve_destination() == (
        "https://evalkit.example/api/otel/v1/traces",
        "ekt_abc",
    )
    assert tracing.headers() == {"Authorization": "Bearer ekt_abc"}
    assert tracing.headers("bot") == {"Authorization": "Bearer ekt_abc", "X-Evalkit-Agent": "bot"}


def test_evalkit_variables_win_over_otel_ones(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://other.example")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer%20otel")
    monkeypatch.setenv("EVALKIT_SERVER_URL", "https://evalkit.example")
    monkeypatch.setenv("EVALKIT_OTEL_TOKEN", "ekt_mine")
    assert tracing.resolve_destination() == (
        "https://evalkit.example/api/otel/v1/traces",
        "ekt_mine",
    )


def test_traces_endpoint_is_used_as_given(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://e.example/api/otel/v1/traces")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "Authorization=Bearer%20t")
    assert tracing.resolve_destination() == ("https://e.example/api/otel/v1/traces", "t")


def test_evalkit_token_goes_to_the_evalkit_server_not_the_otel_endpoint(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://vendor.example")
    monkeypatch.setenv("EVALKIT_SERVER_URL", "https://evalkit.example")
    monkeypatch.setenv("EVALKIT_OTEL_TOKEN", "ekt_mine")
    assert tracing.resolve_destination() == (
        "https://evalkit.example/api/otel/v1/traces",
        "ekt_mine",
    )


def test_an_otel_header_token_needs_an_otel_endpoint(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer%20vendor")
    monkeypatch.setenv("EVALKIT_SERVER_URL", "https://evalkit.example")
    with pytest.raises(MissingCredential):
        tracing.resolve_destination()


def test_no_token_names_the_otel_variable(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-other=1")
    with pytest.raises(MissingCredential, match="OTEL_EXPORTER_OTLP_TRACES_HEADERS"):
        tracing.resolve_destination()
