from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import IO

import httpx2
from pydantic import ValidationError

from evalkit.contracts.atif import Trajectory, TrajectoryValidationError
from evalkit.contracts.enums import RunStatus, TrajectoryStatus
from evalkit.contracts.harness import (
    Capabilities,
    ConversationMessage,
    FileRef,
    InputAnswer,
    PendingInput,
    RunConversation,
    RunCreated,
    RunMetadata,
)
from evalkit.contracts.harness import RunStatus as HarnessStatus
from evalkit.core.conversation.players import PlayerFailed
from evalkit.core.conversation.trajectory_merge import (
    TurnMark,
    TurnTrajectory,
    align_turns,
    check_session_trajectory,
    from_messages,
    merge_turns,
)
from evalkit.core.conversation.transport import (
    Exchange,
    Message,
    TurnReply,
    TurnRequest,
    reply_text,
)
from evalkit.core.harness import AnswerRefused, HarnessClient, RunTimeout

LOGGER = logging.getLogger(__name__)

AnswerPause = Callable[[PendingInput, Sequence[Message]], Awaitable[InputAnswer]]
TrajectoryFetch = tuple[Trajectory | None, TrajectoryStatus | None, str | None]


class HarnessTransport:
    def __init__(
        self,
        client: HarnessClient,
        caps: Capabilities,
        *,
        input: dict,
        files: Sequence[tuple[str, bytes | IO[bytes]]] | None,
        file_refs: list[FileRef] | None,
        model: str | None,
        metadata: RunMetadata,
        conversation_timeout_s: float | None,
        answer: AnswerPause | None = None,
    ) -> None:
        self._client = client
        self._caps = caps
        self._input = input
        self._files = files
        self._file_refs = file_refs
        self._model = model
        self._metadata = metadata
        self._answer = answer if caps.accepts.user_input else None
        self._deadline: float | None = None
        self._timeout_error = ""
        if conversation_timeout_s is not None:
            self._deadline = time.monotonic() + conversation_timeout_s
            self._timeout_error = f"conversation timed out after {conversation_timeout_s:g}s"
        self._completed_turns = 0
        self._first_model: tuple[int, str] | None = None
        self._turns: list[TurnTrajectory] = []
        self._marks: list[TurnMark] = []
        self.session_id: str | None = None
        self.run_ids: list[str] = []
        self.last_status: HarnessStatus | None = None
        self.timed_out = False
        self.notes: list[str] = []

    async def send_turn(self, request: TurnRequest) -> TurnReply:
        started, clock = datetime.now(UTC), time.monotonic()
        if self._deadline is not None and clock >= self._deadline:
            self.timed_out = True
            return self._failed(self._timeout_error, clock, status=RunStatus.TIMEOUT)
        try:
            created = await self._create(request)
        except (httpx2.HTTPError, ValidationError) as exc:
            if request.turn == 1:
                raise
            return self._failed(_start_error(request.turn, exc), clock)
        violation = self._violation(request.turn, created)
        if violation is not None:
            if created.run_id not in self.run_ids:
                await self._stop(created.run_id)
            error = f"harness protocol violation: {violation}"
            return self._failed(error, clock, run_id=created.run_id)
        self.session_id = created.session_id
        self.run_ids.append(created.run_id)
        exchanges: list[Exchange] = []
        reply = await self._poll(created.run_id, request, clock, exchanges)
        reply = reply.model_copy(update={"exchanges": tuple(exchanges)})
        user, answer = request.messages[-1].content, reply_text(reply.answer, reply.output)
        self._turns.append(
            TurnTrajectory(
                turn=request.turn,
                run_id=created.run_id,
                user=user,
                answer=answer,
                trajectory=None,
            )
        )
        self._marks.append(
            TurnMark(started=started, user=user, answer=answer, finished=datetime.now(UTC))
        )
        if reply.status == RunStatus.COMPLETED:
            self._completed_turns += 1
        return reply

    async def fetch_trajectory(self) -> TrajectoryFetch:
        if not self._caps.provides.trajectory or not self._turns:
            return None, None, None
        if self._caps.provides.session_trajectory:
            return await self._session_trajectory()
        turns = [
            await self._turn_trajectory(turn, run_id)
            for turn, run_id in zip(self._turns, self.run_ids, strict=True)
        ]
        return merge_turns(turns, self.session_id)

    async def _create(self, request: TurnRequest) -> RunCreated:
        for _, data in self._files or ():
            if not isinstance(data, bytes):
                data.seek(0)
        conversation = RunConversation(
            session_id=self.session_id,
            messages=[
                ConversationMessage(role=m.role, content=m.content) for m in request.messages
            ],
        )
        return await self._client.create_run(
            self._input,
            self._files,
            self._file_refs,
            self._model,
            self._metadata.model_copy(update={"turn": request.turn}),
            conversation,
            user_input=self._answer is not None,
        )

    def _violation(self, turn: int, created: RunCreated) -> str | None:
        if created.session_id is None:
            return f"turn {turn} returned no session_id"
        if self.session_id is not None and created.session_id != self.session_id:
            return (
                f"turn {turn} returned session_id {created.session_id}, "
                f"but the conversation is in session {self.session_id}"
            )
        if created.run_id in self.run_ids:
            return (
                f"turn {turn} returned run id {created.run_id}, "
                "which an earlier turn of this conversation already used"
            )
        return None

    async def _poll(
        self, run_id: str, request: TurnRequest, clock: float, exchanges: list[Exchange]
    ) -> TurnReply:
        turn, answer_pause = request.turn, self._answer

        async def answer(pending: PendingInput) -> InputAnswer:
            assert answer_pause is not None
            in_run = [m for exchange in exchanges for m in exchange.messages()]
            found = await answer_pause(pending, (*request.messages, *in_run))
            exchanges.append(Exchange(pending=pending, answer=found))
            return found

        run_timeout = self._client.agent.settings.run_timeout_seconds
        left = run_timeout if self._deadline is None else self._deadline - time.monotonic()
        bound_by_conversation = left < run_timeout
        self.last_status = None
        try:
            status = await self._client.poll_until_terminal(
                run_id,
                timeout_seconds=max(min(left, run_timeout), 0),
                answer=answer if answer_pause is not None else None,
            )
        except RunTimeout as exc:
            self.last_status = exc.last_status
            self.timed_out = bound_by_conversation
            run_error = f"run timed out after {run_timeout}s"
            error = self._timeout_error if bound_by_conversation else run_error
            return self._failed(error, clock, status=RunStatus.TIMEOUT, run_id=run_id)
        except PlayerFailed as exc:
            return await self._invalid(run_id, f"simulated user failed: {exc}", clock)
        except AnswerRefused as exc:
            reason = f"the agent did not take the simulated user's answer: {exc}"
            return await self._invalid(run_id, reason, clock)
        except ValidationError as exc:
            if answer_pause is not None:
                # The run may be waiting for an answer to the question evalkit could not read.
                await self._stop(run_id)
            error = f"harness protocol violation: {exc.errors()[0]['msg']}"
            return self._failed(error, clock, run_id=run_id)
        except httpx2.HTTPError as exc:
            if turn == 1:
                raise
            await self._stop(run_id)
            return self._failed(f"turn {turn} status poll failed: {exc}", clock, run_id=run_id)
        except asyncio.CancelledError:
            await asyncio.shield(self._stop(run_id))
            raise
        self.last_status = status
        if status.status == "completed":
            self._compare_model(turn, status.model)
        ended_without_error = status.status != "completed" and status.error is None
        return TurnReply(
            answer=status.answer,
            output=status.output,
            error=f"run ended with status {status.status}" if ended_without_error else status.error,
            status=RunStatus(status.status),
            model=status.model,
            ended=status.conversation_ended,
            run_id=run_id,
            session_id=self.session_id,
            wall_ms=_elapsed_ms(clock),
        )

    async def _invalid(self, run_id: str, reason: str, clock: float) -> TurnReply:
        await self._stop(run_id)
        return TurnReply(
            status=RunStatus.CANCELLED,
            invalid_reason=reason,
            run_id=run_id,
            session_id=self.session_id,
            wall_ms=_elapsed_ms(clock),
        )

    async def _stop(self, run_id: str) -> None:
        if not self._caps.accepts.stop:
            return
        try:
            await self._client.stop(run_id)
        except httpx2.HTTPError as exc:
            LOGGER.warning("stopping run %s failed: %s", run_id, exc)

    def _compare_model(self, turn: int, model: str) -> None:
        if self._first_model is None:
            self._first_model = (turn, model)
            return
        first_turn, first_model = self._first_model
        if model != first_model:
            note = f"turn {turn} ran on {model}, turn {first_turn} on {first_model}"
            LOGGER.warning("conversation in session %s: %s", self.session_id, note)
            self.notes.append(note)

    def _failed(
        self,
        error: str,
        clock: float,
        *,
        status: RunStatus = RunStatus.FAILED,
        run_id: str | None = None,
    ) -> TurnReply:
        return TurnReply(
            error=error,
            status=status,
            run_id=run_id,
            session_id=self.session_id,
            wall_ms=_elapsed_ms(clock),
        )

    async def _session_trajectory(self) -> TrajectoryFetch:
        run_id = self.run_ids[-1]
        try:
            trajectory = await self._client.trajectory(run_id)
        except TrajectoryValidationError as exc:
            LOGGER.warning("trajectory for run %s failed ATIF validation: %s", run_id, exc)
            return self._messages_alone("the session trajectory is not valid ATIF")
        except httpx2.HTTPError as exc:
            LOGGER.warning("trajectory fetch for run %s failed: %s", run_id, exc)
            return self._messages_alone("the session trajectory could not be fetched")
        aligned = align_turns(trajectory, self._marks)
        note = check_session_trajectory(trajectory, aligned, self._completed_turns)
        status = TrajectoryStatus.VALID if note is None else TrajectoryStatus.PARTIAL
        return aligned, status, note

    def _messages_alone(self, reason: str) -> TrajectoryFetch:
        document = from_messages(self._marks, self.session_id)
        return document, TrajectoryStatus.UNAVAILABLE, f"{reason}; only the messages are stored"

    async def _turn_trajectory(self, turn: TurnTrajectory, run_id: str) -> TurnTrajectory:
        try:
            trajectory = await self._client.trajectory(run_id)
        except (TrajectoryValidationError, httpx2.HTTPError) as exc:
            LOGGER.warning("trajectory fetch for run %s failed: %s", run_id, exc)
            return turn.model_copy(update={"note": f"turn {turn.turn}: {exc}"})
        return turn.model_copy(update={"trajectory": trajectory})


def _start_error(turn: int, exc: httpx2.HTTPError | ValidationError) -> str:
    if isinstance(exc, ValidationError):
        return f"harness protocol violation: {exc.errors()[0]['msg']}"
    return f"turn {turn} could not start: {exc}"


def _elapsed_ms(clock: float) -> int:
    return int((time.monotonic() - clock) * 1000)
