from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.util.re import parse_env_headers

from evalkit.client import connection
from evalkit.credentials import MissingCredential

OTEL_TOKEN_ENV = "EVALKIT_OTEL_TOKEN"
SERVER_URL_ENV = "EVALKIT_SERVER_URL"
OTLP_HEADERS_ENVS = ("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "OTEL_EXPORTER_OTLP_HEADERS")
OTLP_TRACES_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
OTLP_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
AGENT_HEADER = "X-Evalkit-Agent"
AGENT_ATTRIBUTE = "evalkit.agent"
STAMPED = ("session.id", "evalkit.experiment_id", "evalkit.case_id", "evalkit.repetition")
EVAL_MARKER = "evalkit.case_id"
MAX_EVAL_TRACES = 10_000
OTEL_TOKEN_HINT = (
    "set OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=<server>/api/otel/v1/traces and "
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20<token>', or "
    "EVALKIT_OTEL_TOKEN=<token>, to a tracing token "
    "(evalkit tokens create --workspace <workspace> --name <name>) before exporting traces; "
    "a login token is not accepted here"
)

LOGGER = logging.getLogger(__name__)
CURRENT_RUN: ContextVar[dict[str, Any] | None] = ContextVar("evalkit_current_run", default=None)
CURRENT_AGENT: ContextVar[str | None] = ContextVar("evalkit_current_agent", default=None)

SpanFilter = Callable[[Any], bool]


class EvalkitSpanProcessor(SpanProcessor):
    def __init__(
        self, exporter: SpanExporter, only: SpanFilter | None = None, require_agent: bool = False
    ) -> None:
        self.batch = BatchSpanProcessor(exporter)
        self.only = only
        self.require_agent = require_agent
        self.warned_untagged = False
        self.max_traces = MAX_EVAL_TRACES
        self.kept_traces: OrderedDict[int, None] = OrderedDict()
        self.lock = threading.Lock()

    def on_start(self, span: Any, parent_context: Context | None = None) -> None:
        agent_name = CURRENT_AGENT.get() or read_parent_agent(parent_context)
        if agent_name is not None:
            span.set_attribute(AGENT_ATTRIBUTE, agent_name)
        attributes = CURRENT_RUN.get()
        if attributes:
            for key in STAMPED:
                if key in attributes:
                    span.set_attribute(key, attributes[key])
        if self.only is not None and self.only(span):
            self.keep_trace(trace_of(span))

    def on_end(self, span: ReadableSpan) -> None:
        if self.require_agent and not names_agent(span):
            self.warn_untagged(span)
            return
        if self.only is None:
            self.batch.on_end(span)
            return
        trace_id = trace_of(span)
        if self.only(span):
            self.keep_trace(trace_id)
        if self.is_kept(trace_id):
            self.batch.on_end(span)

    def warn_untagged(self, span: ReadableSpan) -> None:
        if self.warned_untagged:
            return
        self.warned_untagged = True
        LOGGER.warning(
            "evalkit dropped span %r: it names no agent; start it inside "
            "tracing.agent(<agent>) or pass agent to tracing.register",
            span.name,
        )

    def is_kept(self, trace_id: int) -> bool:
        with self.lock:
            if trace_id not in self.kept_traces:
                return False
            self.kept_traces.move_to_end(trace_id)
            return True

    def keep_trace(self, trace_id: int) -> None:
        with self.lock:
            self.kept_traces[trace_id] = None
            self.kept_traces.move_to_end(trace_id)
            while len(self.kept_traces) > self.max_traces:
                self.kept_traces.popitem(last=False)

    def shutdown(self) -> None:
        self.batch.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.batch.force_flush(timeout_millis)


def configure(
    provider: TracerProvider, exporter: SpanExporter, only: SpanFilter | None = None
) -> None:
    provider.add_span_processor(EvalkitSpanProcessor(exporter, only))


def trace_of(span: Any) -> int:
    return span.get_span_context().trace_id


def read_parent_agent(parent_context: Context | None) -> str | None:
    attributes = getattr(trace.get_current_span(parent_context), "attributes", None) or {}
    value = attributes.get(AGENT_ATTRIBUTE)
    return str(value) if value else None


def names_agent(span: ReadableSpan) -> bool:
    resource = span.resource.attributes if span.resource else {}
    return bool((span.attributes or {}).get(AGENT_ATTRIBUTE) or resource.get(AGENT_ATTRIBUTE))


def collector_url(server_url: str) -> str:
    return f"{server_url.rstrip('/')}/api/otel/v1/traces"


def read_otlp_bearer() -> str | None:
    for name in OTLP_HEADERS_ENVS:
        value = os.environ.get(name)
        if not value:
            continue
        authorization = parse_env_headers(value).get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            return token.strip()
    return None


def read_otlp_endpoint() -> str | None:
    traces_endpoint = os.environ.get(OTLP_TRACES_ENDPOINT_ENV)
    if traces_endpoint:
        return traces_endpoint
    endpoint = os.environ.get(OTLP_ENDPOINT_ENV)
    return f"{endpoint.rstrip('/')}/v1/traces" if endpoint else None


def resolve_destination() -> tuple[str, str]:
    token = os.environ.get(OTEL_TOKEN_ENV)
    if token:
        server = os.environ.get(SERVER_URL_ENV) or connection.active().url
        return collector_url(server), token
    endpoint, bearer = read_otlp_endpoint(), read_otlp_bearer()
    if endpoint and bearer:
        return endpoint, bearer
    raise MissingCredential(OTEL_TOKEN_HINT)


def headers(agent: str | None = None) -> dict[str, str]:
    _, token = resolve_destination()
    found = {"Authorization": f"Bearer {token}"}
    if agent is not None:
        found[AGENT_HEADER] = agent
    return found


def exporter(agent: str | None = None) -> OTLPSpanExporter:
    endpoint, _ = resolve_destination()
    return OTLPSpanExporter(endpoint=endpoint, headers=headers(agent))


def processor(agent: str | None = None, only: SpanFilter | None = None) -> EvalkitSpanProcessor:
    return EvalkitSpanProcessor(exporter(agent), only, require_agent=agent is None)


@contextmanager
def agent(name: str) -> Iterator[None]:
    """Tag every span started inside the block with the agent it belongs to.

    One process can run several agents and export with one tracing token: wrap each
    agent's work in its own block. Spans get the `evalkit.agent` attribute, which the
    server reads before the agent `register` names; a span started outside any block
    takes its parent span's agent, so work handed to another thread with the trace
    context keeps it. Blocks nest; the inner one wins. Only evalkit's span processor
    stamps spans: use it with `tracing.register` or `tracing.processor`.

    Args:
        name: The agent, e.g. `support-bot` (an agent in the token's workspace) or
            `support-bot@dev`.
    """
    token = CURRENT_AGENT.set(name)
    try:
        yield
    finally:
        CURRENT_AGENT.reset(token)


def is_eval_span(span: Any) -> bool:
    return EVAL_MARKER in (span.attributes or {})


@contextmanager
def eval_run(metadata: dict[str, Any]) -> Iterator[None]:
    attributes = {
        "session.id": metadata.get("session_id"),
        "evalkit.experiment_id": metadata.get("experiment_id"),
        "evalkit.case_id": metadata.get("case_id"),
        "evalkit.repetition": metadata.get("repetition"),
    }
    token = CURRENT_RUN.set({k: v for k, v in attributes.items() if v is not None})
    try:
        yield
    finally:
        CURRENT_RUN.reset(token)


def register(agent: str | None = None, only: SpanFilter | None = None) -> None:
    """Send this process's OpenTelemetry spans to the evalkit server.

    Adds an exporter to the global tracer provider, or creates one when none is set.
    Call it after your own tracing setup, so it joins your provider. With
    `EVALKIT_OTEL_TOKEN` set, spans go to `EVALKIT_SERVER_URL` or the server you
    logged in to. Otherwise they go to `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (or
    `OTEL_EXPORTER_OTLP_ENDPOINT`) with the token from
    `OTEL_EXPORTER_OTLP_TRACES_HEADERS` (or `OTEL_EXPORTER_OTLP_HEADERS`), as
    `Authorization=Bearer%20<token>`; both must be set. Mint a tracing token with
    `evalkit tokens create --workspace <workspace> --name <name>`. A person's login
    is not accepted, because it expires under a long-running process.

    Args:
        agent: The agent every span belongs to, e.g. `myagent` or `myagent@dev`. Leave
            it out when the process runs several agents, and wrap each agent's work in
            `tracing.agent(name)`. Without it, a span that names no agent, by itself or
            through its parent span, is not exported, and a warning is logged once.
        only: Export only the spans this function returns `True` for.
    """
    span_processor = processor(agent, only)
    current = trace.get_tracer_provider()
    if isinstance(current, TracerProvider):
        provider = current
    else:
        resource = Resource.create({AGENT_ATTRIBUTE: agent} if agent is not None else {})
        provider = TracerProvider(resource=resource)
        trace.set_tracer_provider(provider)
    provider.add_span_processor(span_processor)
