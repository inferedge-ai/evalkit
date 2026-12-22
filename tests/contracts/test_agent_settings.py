import pytest
from pydantic import ValidationError

from evalkit.contracts.settings import AgentSettings


@pytest.mark.parametrize("fields", [{"trace_source": "phx"}, {"project": "ra"}])
def test_trace_source_and_project_go_together(fields):
    with pytest.raises(ValidationError, match="trace_source and project go together"):
        AgentSettings(**fields)


def test_trace_source_defaults():
    plain = AgentSettings()
    assert plain.trace_source is None and plain.project is None
    assert plain.import_settle_seconds == 15 and plain.import_wait_seconds == 120


def test_conversation_timeout_defaults_to_an_hour_and_is_at_least_one_second():
    assert AgentSettings().conversation_timeout_seconds == 3600
    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        AgentSettings(conversation_timeout_seconds=0)
