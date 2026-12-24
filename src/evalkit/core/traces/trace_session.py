from collections.abc import Iterable

from evalkit.contracts.esf import MappingDocument
from evalkit.core.traces.mapping import mapping_for, read_kind
from evalkit.core.traces.raw import RawSpan


def group_by_trace(spans: Iterable[RawSpan]) -> dict[str, list[RawSpan]]:
    by_trace: dict[str, list[RawSpan]] = {}
    for span in spans:
        by_trace.setdefault(span.trace_id, []).append(span)
    return by_trace


def is_llm_span(raw: RawSpan, active: MappingDocument | None) -> bool:
    return read_kind(raw, mapping_for(raw.attributes, active)) == "llm"


def find_llm_traces(spans: Iterable[RawSpan], active: MappingDocument | None) -> list[str]:
    return [
        trace_id
        for trace_id, group in group_by_trace(spans).items()
        if any(is_llm_span(span, active) for span in group)
    ]
