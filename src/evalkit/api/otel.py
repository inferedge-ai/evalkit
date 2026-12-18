from __future__ import annotations

import gzip
import io
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue
from opentelemetry.proto.trace.v1.trace_pb2 import (
    Span as ProtoSpan,
)
from opentelemetry.proto.trace.v1.trace_pb2 import (
    Status as ProtoStatus,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from evalkit.api.access import TenantStores, build_tenant_stores, load_actor, workspace_ref
from evalkit.api.auth import CollectorPrincipal, Principal
from evalkit.api.deps import ConfigDep
from evalkit.contracts.enums import TrajectorySource
from evalkit.contracts.esf import MappingDocument
from evalkit.core.access import Actor, WorkspaceRef, can_write
from evalkit.core.agents import AgentDefinition, UnknownAgent, explicit
from evalkit.core.traces.auto_agent import (
    build_auto_agent_name,
    find_earliest,
    find_llm_preset,
    find_root,
    is_ai_span,
)
from evalkit.core.traces.mapping import session_id_of
from evalkit.core.traces.presets import read_preset
from evalkit.core.traces.raw import RawSpan
from evalkit.core.traces.trace_session import group_by_trace
from evalkit.core.workspace import Reference, parse_reference, slug
from evalkit.db.models import User

router = APIRouter(prefix="/api/otel/v1", tags=["otel"])
LOGGER = logging.getLogger(__name__)

AGENT_HEADER = "X-Evalkit-Agent"
AGENT_ATTRIBUTE = "evalkit.agent"
PROTOBUF = "application/x-protobuf"
SPAN_KINDS = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}
STATUS_CODES = {0: "UNSET", 1: "OK", 2: "ERROR"}
Resolved = list[tuple[AgentDefinition, list[RawSpan]]]
NOT_AI = (
    "name no agent and are not LLM, agent or RAG spans; name the agent with the "
    f"{AGENT_ATTRIBUTE} span or resource attribute, or the {AGENT_HEADER} header, to send them"
)
NO_LLM_SPAN = (
    "name no agent and their traces have no LLM span; name the agent with the "
    f"{AGENT_ATTRIBUTE} span or resource attribute, or the {AGENT_HEADER} header"
)


@dataclass
class Refused:
    spans: int = 0
    reasons: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)

    def add(self, spans: list[RawSpan], reason: str, message: str) -> None:
        self.spans += len(spans)
        self.reasons.append(reason)
        self.messages.append(f"{len(spans)} spans {message}")


def _enum_from_json(value: Any, enum: Any, names: dict[int, str], default: str) -> str:
    number = (
        enum.Value(value) if isinstance(value, str) and not value.isdigit() else int(value or 0)
    )
    return names.get(number, default)


def _any_value(value: AnyValue) -> Any:
    kind = value.WhichOneof("value")
    if kind is None:
        return None
    if kind == "array_value":
        return [_any_value(v) for v in value.array_value.values]
    if kind == "kvlist_value":
        return {kv.key: _any_value(kv.value) for kv in value.kvlist_value.values}
    if kind == "bytes_value":
        return value.bytes_value.hex()
    return getattr(value, kind)


def _attributes(items: Any) -> dict[str, Any]:
    return {kv.key: _any_value(kv.value) for kv in items}


def _time(nanos: int) -> datetime | None:
    return datetime.fromtimestamp(nanos / 1e9, tz=UTC) if nanos else None


def _iso(nanos: int) -> str | None:
    at = _time(nanos)
    return at.isoformat() if at else None


def _from_proto(span: ProtoSpan, resource: dict[str, Any], scope: str | None) -> RawSpan:
    start = _time(span.start_time_unix_nano)
    if start is None:
        raise HTTPException(status_code=400, detail=f"span {span.name!r} has no start time")
    return RawSpan(
        trace_id=span.trace_id.hex(),
        span_id=span.span_id.hex(),
        parent_span_id=span.parent_span_id.hex() or None,
        name=span.name,
        kind=SPAN_KINDS.get(span.kind, "INTERNAL"),
        start_time=start,
        end_time=_time(span.end_time_unix_nano),
        status_code=STATUS_CODES.get(span.status.code, "UNSET"),
        status_message=span.status.message or None,
        attributes=_attributes(span.attributes),
        events=[
            {
                "name": e.name,
                "time": _iso(e.time_unix_nano),
                "attributes": _attributes(e.attributes),
            }
            for e in span.events
        ],
        resource=resource,
        scope=scope,
        dropped_attributes_count=span.dropped_attributes_count,
    )


def _json_any(value: dict[str, Any]) -> Any:
    if "stringValue" in value:
        return value["stringValue"]
    if "intValue" in value:
        return int(value["intValue"])
    if "doubleValue" in value:
        return float(value["doubleValue"])
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "arrayValue" in value:
        return [_json_any(v) for v in value["arrayValue"].get("values", [])]
    if "kvlistValue" in value:
        return {kv["key"]: _json_any(kv["value"]) for kv in value["kvlistValue"].get("values", [])}
    if "bytesValue" in value:
        return value["bytesValue"]
    return None


def _json_attributes(items: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {kv["key"]: _json_any(kv.get("value", {})) for kv in items or []}


def _from_json(span: dict[str, Any], resource: dict[str, Any], scope: str | None) -> RawSpan:
    start = _time(int(span.get("startTimeUnixNano") or 0))
    if start is None:
        raise HTTPException(status_code=400, detail="span without startTimeUnixNano")
    status = span.get("status") or {}
    return RawSpan(
        trace_id=span["traceId"],
        span_id=span["spanId"],
        parent_span_id=span.get("parentSpanId") or None,
        name=span.get("name", ""),
        kind=_enum_from_json(span.get("kind"), ProtoSpan.SpanKind, SPAN_KINDS, "INTERNAL"),
        start_time=start,
        end_time=_time(int(span.get("endTimeUnixNano") or 0)),
        status_code=_enum_from_json(
            status.get("code"), ProtoStatus.StatusCode, STATUS_CODES, "UNSET"
        ),
        status_message=status.get("message") or None,
        attributes=_json_attributes(span.get("attributes")),
        events=[
            {
                "name": e.get("name"),
                "time": _iso(int(e.get("timeUnixNano") or 0)),
                "attributes": _json_attributes(e.get("attributes")),
            }
            for e in span.get("events") or []
        ],
        resource=resource,
        scope=scope,
        dropped_attributes_count=int(span.get("droppedAttributesCount") or 0),
    )


def _decode(body: bytes, content_type: str) -> list[RawSpan]:
    spans: list[RawSpan] = []
    if content_type.startswith(PROTOBUF):
        request = ExportTraceServiceRequest.FromString(body)
        for resource_spans in request.resource_spans:
            resource = _attributes(resource_spans.resource.attributes)
            for scope_spans in resource_spans.scope_spans:
                scope = scope_spans.scope.name or None
                spans.extend(_from_proto(span, resource, scope) for span in scope_spans.spans)
        return spans
    if content_type.startswith("application/json"):
        payload = json.loads(body)
        for resource_spans in payload.get("resourceSpans", []):
            resource = _json_attributes((resource_spans.get("resource") or {}).get("attributes"))
            for scope_spans in resource_spans.get("scopeSpans", []):
                scope = (scope_spans.get("scope") or {}).get("name") or None
                spans.extend(
                    _from_json(span, resource, scope) for span in scope_spans.get("spans", [])
                )
        return spans
    raise HTTPException(
        status_code=415,
        detail=f"unsupported content type {content_type!r}; send {PROTOBUF} or application/json",
    )


def decode_otlp(body: bytes, content_type: str) -> list[RawSpan]:
    try:
        return _decode(body, content_type)
    except (DecodeError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"malformed OTLP body: {exc!r}") from exc


class Rejected(HTTPException):
    def __init__(self, status_code: int, detail: str, reason: str, agent: str | None) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.reason = reason
        self.agent = agent


def _reason(exc: StarletteHTTPException) -> str:
    if isinstance(exc, Rejected):
        return exc.reason
    if exc.status_code == 401:
        return "expired token" if exc.detail == "token expired" else "invalid token"
    if exc.status_code == 403:
        return "forbidden"
    if exc.status_code == 413:
        return "too large"
    return "malformed"


async def log_rejection(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    if request.url.path.startswith(router.prefix):
        agent = exc.agent if isinstance(exc, Rejected) else request.headers.get(AGENT_HEADER)
        reason = _reason(exc)
        LOGGER.warning(
            "otel export rejected: status=%s reason=%s agent=%s detail=%s",
            exc.status_code,
            reason,
            agent,
            exc.detail,
            extra={
                "otel_rejection": {
                    "status": exc.status_code,
                    "reason": reason,
                    "agent": agent,
                    "detail": exc.detail,
                }
            },
        )
    return await http_exception_handler(request, exc)


def _named_agent(span: RawSpan, header: str | None) -> str | None:
    for source in (span.attributes, span.resource):
        value = source.get(AGENT_ATTRIBUTE)
        if value:
            return str(value)
    return header


def _token_agent(named: str | None, bound: AgentDefinition) -> None:
    ref = Reference(bound.name, bound.workspace)
    if named is None:
        return
    try:
        parsed = parse_reference(named, bound.workspace)
    except ValueError as exc:
        raise Rejected(400, str(exc), "malformed", named) from exc
    if parsed != ref:
        raise Rejected(
            403, f"token is bound to {slug(ref)}, batch names {named}", "forbidden", named
        )


def _user_agent(named: str, user: User) -> Reference:
    try:
        return parse_reference(named, user.username)
    except ValueError as exc:
        raise Rejected(400, str(exc), "malformed", named) from exc


async def _user_record(ref: Reference, actor: Actor, stores: TenantStores) -> AgentDefinition:
    agent = await stores.agents.find(explicit(ref))
    if agent is None:
        unknown = UnknownAgent(explicit(ref)).args[0]
        raise Rejected(404, unknown, "unknown agent", explicit(ref))
    ws = await workspace_ref(stores, agent.workspace)
    if not can_write(actor, ws):
        raise Rejected(403, f"you cannot export traces for {agent.ref}", "forbidden", agent.ref)
    return _live(agent, ws)


def _check_workspace_live(ws: WorkspaceRef, agent: str | None) -> None:
    if ws.archived:
        raise Rejected(409, f"workspace {ws.name} is archived", "archived", agent)


def _live(agent: AgentDefinition, ws: WorkspaceRef) -> AgentDefinition:
    _check_workspace_live(ws, agent.ref)
    if agent.archived:
        raise Rejected(409, f"agent {agent.ref} is archived", "archived", agent.ref)
    return agent


def _parse_workspace_agent(named: str, workspace: str) -> Reference:
    try:
        ref = parse_reference(named, workspace)
    except ValueError as exc:
        raise Rejected(400, str(exc), "malformed", named) from exc
    if ref.workspace != workspace:
        raise Rejected(
            403, f"token is bound to @{workspace}, batch names {named}", "forbidden", named
        )
    return ref


async def _load_workspace_agent(
    ref: Reference, ws: WorkspaceRef, stores: TenantStores
) -> AgentDefinition:
    agent = await stores.agents.find(explicit(ref))
    if agent is None:
        unknown = UnknownAgent(explicit(ref)).args[0]
        raise Rejected(404, unknown, "unknown agent", explicit(ref))
    return _live(agent, ws)


def _attach_unnamed_to_named(
    resolved: Resolved, unnamed: list[RawSpan]
) -> tuple[Resolved, list[RawSpan]]:
    tops: dict[str, tuple[tuple[bool, datetime], int]] = {}
    for index, (_, spans) in enumerate(resolved):
        for span in spans:
            key = (span.parent_span_id is not None, span.start_time)
            top = tops.get(span.trace_id)
            if top is None or key < top[0]:
                tops[span.trace_id] = (key, index)
    joined = [list(spans) for _, spans in resolved]
    rest: list[RawSpan] = []
    for span in unnamed:
        top = tops.get(span.trace_id)
        if top is None:
            rest.append(span)
        else:
            joined[top[1]].append(span)
    return [(agent, joined[i]) for i, (agent, _) in enumerate(resolved)], rest


def _refuse_archived(agent: AgentDefinition, spans: list[RawSpan], refused: Refused) -> bool:
    if agent.archived:
        refused.add(
            spans,
            f"archived agent {agent.ref}",
            f"go to the archived agent {agent.ref}; restore it to collect them",
        )
    return agent.archived


async def _resolve_unnamed(
    spans: list[RawSpan], ws: WorkspaceRef, created_by: int | None, stores: TenantStores
) -> tuple[Resolved, Refused]:
    _check_workspace_live(ws, None)
    refused = Refused()
    not_ai = [span for span in spans if not is_ai_span(span)]
    if not_ai:
        refused.add(not_ai, "no agent and not an ai span", NOT_AI)
    by_trace = group_by_trace(span for span in spans if is_ai_span(span))
    holders = await stores.spans.find_trace_agents(ws.id, list(by_trace))
    by_holder: dict[int, list[RawSpan]] = {}
    by_name: dict[str, list[RawSpan]] = {}
    presets: dict[str, str] = {}
    no_llm: list[RawSpan] = []
    for trace_id, group in by_trace.items():
        holder = holders.get(trace_id)
        if holder is not None:
            by_holder.setdefault(holder, []).extend(group)
            continue
        preset = find_llm_preset(group)
        if preset is None:
            no_llm.extend(group)
            continue
        name = build_auto_agent_name(find_root(group) or find_earliest(group))
        by_name.setdefault(name, []).extend(group)
        presets.setdefault(name, preset)
    if no_llm:
        refused.add(no_llm, "no agent and no llm span", NO_LLM_SPAN)
    resolved: Resolved = []
    for agent_id, group in by_holder.items():
        holder_agent = await stores.agents.get_by_id(agent_id)
        if not _refuse_archived(holder_agent, group, refused):
            resolved.append((holder_agent, group))
    for name, group in by_name.items():
        agent = await _ensure_auto_agent(name, presets[name], ws, created_by, stores)
        if not _refuse_archived(agent, group, refused):
            resolved.append((agent, group))
    if refused.spans:
        LOGGER.info(
            "otel spans refused: workspace=%s spans=%s reason=%s",
            ws.name,
            refused.spans,
            ", ".join(refused.reasons),
        )
    return resolved, refused


async def _ensure_auto_agent(
    name: str,
    preset: str,
    ws: WorkspaceRef,
    created_by: int | None,
    stores: TenantStores,
) -> AgentDefinition:
    agent, created = await stores.agents.find_or_create(
        ws,
        name,
        trajectory_source=TrajectorySource.OTEL,
        mapping=json.loads(read_preset(preset)),
        created_by=created_by,
    )
    if created:
        LOGGER.info("auto agent created: workspace=%s agent=%s preset=%s", ws.name, name, preset)
    return agent


async def _resolve_for_workspace(
    workspace_id: int,
    groups: dict[str | None, list[RawSpan]],
    stores: TenantStores,
) -> tuple[Resolved, Refused]:
    ws = await stores.workspaces.get_by_id(workspace_id)
    by_ref: dict[Reference, list[RawSpan]] = {}
    for named, spans in groups.items():
        if named is not None:
            by_ref.setdefault(_parse_workspace_agent(named, ws.name), []).extend(spans)
    resolved = [
        (await _load_workspace_agent(ref, ws, stores), spans) for ref, spans in by_ref.items()
    ]
    resolved, unnamed = _attach_unnamed_to_named(resolved, groups.get(None, []))
    if not unnamed:
        return resolved, Refused()
    auto, refused = await _resolve_unnamed(unnamed, ws, None, stores)
    return resolved + auto, refused


async def _resolve_for_user(
    user: User, groups: dict[str | None, list[RawSpan]], stores: TenantStores
) -> tuple[Resolved, Refused]:
    async with stores.session() as session:
        actor = await load_actor(session, user)
    by_ref: dict[Reference, list[RawSpan]] = {}
    for named, spans in groups.items():
        if named is not None:
            by_ref.setdefault(_user_agent(named, user), []).extend(spans)
    resolved = [(await _user_record(ref, actor, stores), spans) for ref, spans in by_ref.items()]
    resolved, unnamed = _attach_unnamed_to_named(resolved, groups.get(None, []))
    if not unnamed:
        return resolved, Refused()
    ws = await workspace_ref(stores, user.username)
    if not can_write(actor, ws):
        raise Rejected(403, f"you cannot export traces to @{ws.name}", "forbidden", None)
    auto, refused = await _resolve_unnamed(unnamed, ws, user.id, stores)
    return resolved + auto, refused


async def _resolve(
    principal: Principal,
    groups: dict[str | None, list[RawSpan]],
    stores: TenantStores,
) -> tuple[Resolved, Refused]:
    if principal.workspace_id is not None:
        return await _resolve_for_workspace(principal.workspace_id, groups, stores)
    if principal.agent_id is not None:
        bound = await stores.agents.get_by_id(principal.agent_id)
        for named in groups:
            _token_agent(named, bound)
        _live(bound, await workspace_ref(stores, bound.workspace))
        return [(bound, [span for spans in groups.values() for span in spans])], Refused()
    assert principal.user is not None
    return await _resolve_for_user(principal.user, groups, stores)


@router.post("/traces")
async def export_traces(
    request: Request,
    principal: CollectorPrincipal,
    cfg: ConfigDep,
) -> Response:
    stores = build_tenant_stores(request.app.state, principal.tenant_id)
    header = request.headers.get(AGENT_HEADER)
    body = await request.body()
    if request.headers.get("content-encoding") == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as unzipped:
            body = unzipped.read(cfg.otel.max_batch_bytes + 1)
        if len(body) > cfg.otel.max_batch_bytes:
            raise Rejected(
                413,
                f"decompressed batch exceeds otel.max_batch_bytes ({cfg.otel.max_batch_bytes})",
                "too large",
                header,
            )
    content_type = request.headers.get("content-type", "")
    spans = decode_otlp(body, content_type)
    groups: dict[str | None, list[RawSpan]] = {}
    for span in spans:
        groups.setdefault(_named_agent(span, header), []).append(span)
    resolved, refused = await _resolve(principal, groups, stores)
    for record, agent_spans in resolved:
        active = await stores.mappings.active(record.id)
        document = MappingDocument.model_validate(active.document) if active else None
        if document is None:
            LOGGER.warning(
                "agent %s has no active span mapping; its spans are stored without a session id",
                record.ref,
            )
        for span in agent_spans:
            span.session_id_hint = session_id_of(span.attributes, document)
        await stores.spans.upsert(record.id, agent_spans)
    response = ExportTraceServiceResponse()
    if refused.spans:
        response.partial_success.rejected_spans = refused.spans
        response.partial_success.error_message = ". ".join(refused.messages)
    if content_type.startswith(PROTOBUF):
        return Response(content=response.SerializeToString(), media_type=PROTOBUF)
    return Response(content=json.dumps(MessageToDict(response)), media_type="application/json")
