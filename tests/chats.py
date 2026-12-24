from evalkit.contracts.atif import validate_trajectory
from evalkit.core.trajectory import TrajectoryView

SOURCES = {"user": "user", "assistant": "agent"}


def chat_view(*messages: tuple[str, str], extra: dict | None = None) -> TrajectoryView:
    steps = [
        {"step_id": i, "source": SOURCES[role], "message": text}
        for i, (role, text) in enumerate(messages, 1)
    ]
    doc: dict = {"schema_version": "ATIF-v1.8", "agent": {"name": "chat"}, "steps": steps}
    return TrajectoryView(validate_trajectory({**doc, "extra": extra} if extra else doc))
