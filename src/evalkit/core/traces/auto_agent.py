from functools import cache

from evalkit.contracts.esf import MappingDocument
from evalkit.core.traces.mapping import read_kind
from evalkit.core.traces.presets import read_preset
from evalkit.core.traces.raw import RawSpan

UNKNOWN = "unknown"
OTEL_DEFAULT_SERVICE = "unknown_service"
MAX_NAME_LENGTH = 150
LLM_PRESETS = ("openinference", "gen_ai")
AI_ATTRIBUTE = "openinference.span.kind"
AI_PREFIXES = ("gen_ai.", "llm.")


def build_auto_agent_name(llm_span: RawSpan) -> str:
    service = str(llm_span.resource.get("service.name") or "").strip()
    if not service or service.startswith(OTEL_DEFAULT_SERVICE):
        service = UNKNOWN
    span_name = llm_span.name.strip() or UNKNOWN
    return f"{service}:{span_name}".replace("@", "_").replace("/", "_")[:MAX_NAME_LENGTH]


def is_ai_span(span: RawSpan) -> bool:
    return any(key == AI_ATTRIBUTE or key.startswith(AI_PREFIXES) for key in span.attributes)


def find_earliest(spans: list[RawSpan]) -> RawSpan:
    return min(spans, key=lambda s: s.start_time)


@cache
def load_preset_document(name: str) -> MappingDocument:
    return MappingDocument.model_validate_json(read_preset(name))


def find_llm_spans(spans: list[RawSpan]) -> tuple[str, list[RawSpan]] | None:
    for name in LLM_PRESETS:
        document = load_preset_document(name)
        llm_spans = [span for span in spans if read_kind(span, document) == "llm"]
        if llm_spans:
            return name, llm_spans
    return None
