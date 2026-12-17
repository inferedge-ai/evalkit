from functools import cache

from evalkit.contracts.esf import MappingDocument
from evalkit.core.traces.mapping import to_esf
from evalkit.core.traces.presets import read_preset
from evalkit.core.traces.raw import RawSpan

UNKNOWN = "unknown"
OTEL_DEFAULT_SERVICE = "unknown_service"
MAX_NAME_LENGTH = 150
OPENINFERENCE_KIND = "openinference.span.kind"
OPENINFERENCE_PREFIX = "llm."


def build_auto_agent_name(root: RawSpan) -> str:
    service = str(root.resource.get("service.name") or "").strip()
    if not service or service.startswith(OTEL_DEFAULT_SERVICE):
        service = UNKNOWN
    span_name = root.name.strip() or UNKNOWN
    return f"{service}:{span_name}".replace("@", "_").replace("/", "_")[:MAX_NAME_LENGTH]


def find_root(spans: list[RawSpan]) -> RawSpan | None:
    return next((s for s in spans if s.parent_span_id is None), None)


def find_earliest(spans: list[RawSpan]) -> RawSpan:
    return min(spans, key=lambda s: s.start_time)


def detect_preset(spans: list[RawSpan]) -> str:
    for span in spans:
        if OPENINFERENCE_KIND in span.attributes or any(
            key.startswith(OPENINFERENCE_PREFIX) for key in span.attributes
        ):
            return "openinference"
    return "gen_ai"


@cache
def load_preset_document(name: str) -> MappingDocument:
    return MappingDocument.model_validate_json(read_preset(name))


def holds_llm_span(spans: list[RawSpan]) -> bool:
    document = load_preset_document(detect_preset(spans))
    return any(to_esf(span, document).kind == "llm" for span in spans)
