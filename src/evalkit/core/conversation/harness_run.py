from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO

from evalkit.contracts.atif import Trajectory
from evalkit.contracts.conversation import ConversationSpec
from evalkit.contracts.enums import RunStatus, TrajectoryStatus
from evalkit.contracts.harness import Capabilities, FileRef, RunMetadata
from evalkit.core.conversation.harness_transport import HarnessTransport
from evalkit.core.conversation.loop import drive_conversation
from evalkit.core.conversation.record import ConversationState, conversation_record
from evalkit.core.conversation.simulated import SimulatedPlayer, SimulatorSetup
from evalkit.core.conversation.stop_judge import stop_judge_for
from evalkit.core.conversation.users import player_for
from evalkit.core.harness import HarnessClient


@dataclass(frozen=True)
class HarnessConversation:
    harness_run_id: str
    session_id: str | None
    status: RunStatus
    answer: str | None
    output: dict | None
    error: str | None
    invalid_reason: str | None
    conversation: dict
    model: str | None
    metrics: dict
    trajectory: Trajectory | None
    trajectory_status: TrajectoryStatus | None
    trajectory_note: str | None
    wall_ms: int


async def converse_on_harness(
    client: HarnessClient,
    caps: Capabilities,
    conversation: dict,
    *,
    input: dict,
    files: Sequence[tuple[str, IO[bytes]]] | None,
    file_refs: list[FileRef] | None,
    model: str | None,
    metadata: RunMetadata,
    simulator: SimulatorSetup | None = None,
) -> HarnessConversation:
    spec = ConversationSpec.model_validate(conversation)
    # The player needs the transport's session id, and the transport the player's answers.
    player = player_for(spec, input, simulator, session_id=lambda: transport.session_id)
    transport = HarnessTransport(
        client,
        caps,
        input=input,
        files=files,
        file_refs=file_refs,
        model=model,
        metadata=metadata,
        conversation_timeout_s=client.agent.settings.conversation_timeout_seconds,
        answer=player.answer if isinstance(player, SimulatedPlayer) else None,
    )
    state = ConversationState()
    checker = stop_judge_for(spec, simulator, session_id=lambda: transport.session_id)
    # The transport holds the conversation's time budget, so it can stop the
    # running turn and still return what the earlier turns produced.
    result = await drive_conversation(
        transport, player, spec, state=state, conversation_timeout_s=None, stop_check=checker
    )
    trajectory, trajectory_status, note = await transport.fetch_trajectory()
    costs = simulator.cost_map if simulator else {}
    record = conversation_record(
        spec,
        state,
        ended_by="timeout" if transport.timed_out else result.ended_by,
        session_id=transport.session_id,
        reason=result.reason,
        notes=[*transport.notes, *player.notes, *(checker.notes if checker else [])],
        simulator=player.record(costs) or None,
        stop_judge=checker.record(costs) if checker else None,
    )
    metrics: dict = {}
    last = transport.last_status
    if last is not None and last.artifacts:
        metrics["artifacts"] = [a.model_dump(exclude_none=True) for a in last.artifacts]
    return HarnessConversation(
        harness_run_id=_last_run_id(transport, state),
        session_id=transport.session_id,
        status=result.status,
        answer=result.answer,
        output=result.output,
        error=result.error,
        invalid_reason=result.invalid_reason,
        conversation=record.model_dump(mode="json"),
        model=next(
            (r.model for r in reversed(state.replies) if r.status is RunStatus.COMPLETED),
            None,
        ),
        metrics=metrics,
        trajectory=trajectory,
        trajectory_status=trajectory_status,
        trajectory_note=note,
        wall_ms=result.wall_ms,
    )


def _last_run_id(transport: HarnessTransport, state: ConversationState) -> str:
    if transport.run_ids:
        return transport.run_ids[-1]
    started = [run_id for run_id in state.run_ids if run_id is not None]
    if not started:
        raise ValueError("the conversation ended before its first turn started a run")
    return started[0]
