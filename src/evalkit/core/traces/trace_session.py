from collections.abc import Iterable, Mapping
from typing import NamedTuple

from evalkit.contracts.esf import MappingDocument
from evalkit.core.traces.mapping import mapping_for, session_id_of, to_esf
from evalkit.core.traces.raw import RawSpan


class TraceFacts(NamedTuple):
    has_session: bool
    has_llm: bool


NO_FACTS = TraceFacts(has_session=False, has_llm=False)


def pick_trace_session(
    trace_id: str, *, root_present: bool, has_session: bool, has_llm: bool
) -> str | None:
    return trace_id if root_present and not has_session and has_llm else None


def is_llm_span(raw: RawSpan, active: MappingDocument | None) -> bool:
    return to_esf(raw, mapping_for(raw.attributes, active)).kind == "llm"


def summarize_trace(
    stored: Iterable[tuple[str | None, RawSpan]], active: MappingDocument | None
) -> TraceFacts:
    rows = list(stored)
    return TraceFacts(
        has_session=any(session_id is not None for session_id, _ in rows),
        has_llm=any(is_llm_span(raw, active) for _, raw in rows),
    )


def group_by_trace(spans: Iterable[RawSpan]) -> dict[str, list[RawSpan]]:
    by_trace: dict[str, list[RawSpan]] = {}
    for span in spans:
        by_trace.setdefault(span.trace_id, []).append(span)
    return by_trace


def set_mapping_hints(spans: list[RawSpan], active: MappingDocument | None) -> list[str]:
    for span in spans:
        span.session_id_hint = session_id_of(span.attributes, active)
    return [
        trace_id
        for trace_id, group in group_by_trace(spans).items()
        if any(s.parent_span_id is None for s in group)
        and not any(s.session_id_hint for s in group)
    ]


def set_trace_sessions(
    spans: list[RawSpan], active: MappingDocument | None, stored: Mapping[str, TraceFacts]
) -> None:
    for trace_id, group in group_by_trace(spans).items():
        root = next((s for s in group if s.parent_span_id is None), None)
        if root is None or any(s.session_id_hint for s in group):
            continue
        facts = stored.get(trace_id, NO_FACTS)
        root.session_id_hint = pick_trace_session(
            trace_id,
            root_present=True,
            has_session=facts.has_session,
            has_llm=facts.has_llm or any(is_llm_span(s, active) for s in group),
        )
