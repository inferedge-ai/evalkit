import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import IO
from urllib.parse import quote

import httpx2

from evalkit.contracts.atif import Trajectory, validate_trajectory
from evalkit.contracts.harness import (
    Capabilities,
    FileList,
    FileRef,
    InputAnswer,
    PendingInput,
    RunConversation,
    RunCreated,
    RunList,
    RunListParams,
    RunMetadata,
    RunStatus,
)
from evalkit.core.agents import AgentDefinition
from evalkit.core.paths import require_safe_path, require_safe_run_id

LOGGER = logging.getLogger(__name__)

TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
GET_ATTEMPTS = 3
MAX_PAUSES = 10
STALE_CONNECTION_ERRORS = (httpx2.RemoteProtocolError, httpx2.ReadError)
# Shorter than the 5s idle keep-alive of uvicorn and Node, so evalkit drops an
# idle connection before the harness closes it under an in-flight poll.
KEEPALIVE_EXPIRY_SECONDS = 2

AnswerInput = Callable[[PendingInput], Awaitable[InputAnswer]]


@dataclass
class HarnessFile:
    size: int | None
    chunks: AsyncIterator[bytes]


async def _response_chunks(resp: httpx2.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in resp.aiter_bytes():
            yield chunk
    finally:
        await resp.aclose()


class RunTimeout(Exception):
    def __init__(self, run_id: str, last_status: RunStatus | None):
        self.run_id = run_id
        self.last_status = last_status
        super().__init__(f"run {run_id} did not reach a terminal status in time")


class AnswerRefused(Exception):
    pass


def _raise_for_status(resp: httpx2.Response) -> None:
    if resp.is_success:
        return
    message = f"harness returned {resp.status_code} for {resp.request.method} {resp.request.url}"
    body = resp.text.strip()
    if body:
        message += f": {body[:1000]}"
    raise httpx2.HTTPStatusError(message, request=resp.request, response=resp)


class HarnessClient:
    def __init__(
        self,
        agent: AgentDefinition,
        api_key: str | None,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        assert agent.harness_url is not None
        self.agent = agent
        self._client = httpx2.AsyncClient(
            base_url=agent.harness_url.rstrip("/"),
            headers={"x-api-key": api_key} if api_key else {},
            timeout=60,
            limits=httpx2.Limits(keepalive_expiry=KEEPALIVE_EXPIRY_SECONDS),
            transport=transport,
        )
        self._capabilities: Capabilities | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, url: str, *, stream: bool = False, **kwargs) -> httpx2.Response:
        for attempt in range(1, GET_ATTEMPTS + 1):
            try:
                request = self._client.build_request("GET", url, **kwargs)
                return await self._client.send(request, stream=stream)
            except STALE_CONNECTION_ERRORS as exc:
                if attempt == GET_ATTEMPTS:
                    raise
                LOGGER.warning(
                    "harness GET %s disconnected (attempt %s/%s), retrying: %r",
                    url,
                    attempt,
                    GET_ATTEMPTS,
                    exc,
                )
        raise AssertionError("unreachable")

    async def capabilities(self) -> Capabilities:
        if self._capabilities is None:
            resp = await self._get("/capabilities")
            _raise_for_status(resp)
            self._capabilities = Capabilities.model_validate(resp.json())
        return self._capabilities

    async def start_run(
        self,
        input: dict,
        files: Sequence[tuple[str, bytes | IO[bytes]]] | None = None,
        file_refs: list[FileRef] | None = None,
        model: str | None = None,
        metadata: RunMetadata | None = None,
    ) -> str:
        created = await self.create_run(input, files, file_refs, model, metadata)
        return created.run_id

    async def create_run(
        self,
        input: dict,
        files: Sequence[tuple[str, bytes | IO[bytes]]] | None = None,
        file_refs: list[FileRef] | None = None,
        model: str | None = None,
        metadata: RunMetadata | None = None,
        conversation: RunConversation | None = None,
        user_input: bool = False,
    ) -> RunCreated:
        payload: dict = {"input": input}
        if model is not None:
            payload["model"] = model
        if metadata is not None:
            payload["metadata"] = metadata.model_dump(exclude_none=True)
        if conversation is not None:
            payload["conversation"] = conversation.model_dump(exclude_none=True)
        if user_input:
            payload["user_input"] = True
        if file_refs:
            payload["files"] = [ref.model_dump(exclude_none=True) for ref in file_refs]
        if files:
            parts: list[
                tuple[str, tuple[str | None, str | bytes, str] | tuple[str, bytes | IO[bytes]]]
            ] = [("payload", (None, json.dumps(payload), "application/json"))]
            parts += [("files", (name, data)) for name, data in files]
            resp = await self._client.post("/runs", files=parts)
        else:
            resp = await self._client.post("/runs", json=payload)
        _raise_for_status(resp)
        return RunCreated.model_validate(resp.json())

    async def status(self, run_id: str) -> RunStatus:
        resp = await self._get(f"/runs/{_run_segment(run_id)}")
        _raise_for_status(resp)
        return RunStatus.model_validate(resp.json())

    async def answer_run(self, run_id: str, answer: InputAnswer) -> None:
        resp = await self._client.post(
            f"/runs/{_run_segment(run_id)}/answer", json=answer.model_dump(exclude_none=True)
        )
        _raise_for_status(resp)

    async def poll_until_terminal(
        self,
        run_id: str,
        timeout_seconds: float | None = None,
        answer: AnswerInput | None = None,
    ) -> RunStatus:
        """A pause past `MAX_PAUSES`, or one with no `answer` to call, stops the run and
        returns it as failed. Time spent in `answer` counts towards the timeout.
        """
        if timeout_seconds is None:
            timeout_seconds = self.agent.settings.run_timeout_seconds
        deadline = time.monotonic() + timeout_seconds
        answers: dict[str, InputAnswer] = {}
        last = await self.status(run_id)
        while last.status not in TERMINAL_STATUSES and time.monotonic() < deadline:
            if last.pending_input is not None:
                problem = _pause_problem(last.pending_input, answer, answers)
                if answer is None or problem is not None:
                    await self._abandon(run_id, last)
                    return RunStatus(status="failed", error=problem, model=last.model)
                try:
                    async with asyncio.timeout(deadline - time.monotonic()) as scope:
                        await self._answer(run_id, last.pending_input, answer, answers)
                except TimeoutError:
                    if not scope.expired():
                        raise
                    break
            await asyncio.sleep(self.agent.settings.poll_interval_seconds)
            last = await self.status(run_id)
        if last.status in TERMINAL_STATUSES:
            return last
        raise RunTimeout(run_id, await self._abandon(run_id, last))

    async def _answer(
        self,
        run_id: str,
        pending: PendingInput,
        answer: AnswerInput,
        answers: dict[str, InputAnswer],
    ) -> None:
        if pending.id not in answers:
            answers[pending.id] = await answer(pending)
        try:
            await self.answer_run(run_id, answers[pending.id])
        except httpx2.HTTPStatusError as exc:
            raise AnswerRefused(str(exc)) from exc
        except httpx2.TransportError as exc:
            LOGGER.warning(
                "answer to %s of run %s may be lost, polling again: %r", pending.id, run_id, exc
            )

    async def _abandon(self, run_id: str, last: RunStatus) -> RunStatus | None:
        caps = await self.capabilities()
        if not caps.accepts.stop:
            LOGGER.warning(
                "run %s was given up and harness does not accept stop — resources may leak",
                run_id,
            )
            return last
        await self.stop(run_id)
        return await self._poll_after_stop(run_id, last)

    async def _poll_after_stop(self, run_id: str, last: RunStatus | None) -> RunStatus | None:
        deadline = time.monotonic() + self.agent.settings.stop_grace_seconds
        while time.monotonic() < deadline:
            last = await self.status(run_id)
            if last.status in TERMINAL_STATUSES:
                return last
            await asyncio.sleep(self.agent.settings.poll_interval_seconds)
        LOGGER.warning(
            "run %s not terminal %ss after stop; fetching its trajectory anyway",
            run_id,
            self.agent.settings.stop_grace_seconds,
        )
        return last

    async def stop(self, run_id: str) -> None:
        resp = await self._client.post(f"/runs/{_run_segment(run_id)}/stop")
        _raise_for_status(resp)

    async def cleanup(self, run_id: str) -> None:
        deadline = time.monotonic() + self.agent.settings.stop_grace_seconds
        path = f"/runs/{_run_segment(run_id)}/cleanup"
        resp = await self._client.post(path)
        while resp.status_code == 409 and time.monotonic() < deadline:
            await asyncio.sleep(self.agent.settings.poll_interval_seconds)
            resp = await self._client.post(path)
        _raise_for_status(resp)

    async def trajectory(self, run_id: str) -> Trajectory:
        resp = await self._get(f"/runs/{_run_segment(run_id)}/trajectory")
        _raise_for_status(resp)
        return validate_trajectory(resp.json())

    async def list_runs(self, params: RunListParams | None = None) -> RunList:
        resp = await self._get("/runs", params=(params or RunListParams()).as_query())
        _raise_for_status(resp)
        return RunList.model_validate(resp.json())

    async def list_files(self, run_id: str) -> FileList:
        resp = await self._get(f"/runs/{_run_segment(run_id)}/files")
        _raise_for_status(resp)
        return FileList.model_validate(resp.json())

    async def _file_response(self, run_id: str, path: str) -> httpx2.Response:
        return await self._get(f"/runs/{_run_segment(run_id)}/files/{_file_path(path)}")

    async def find_file(self, run_id: str, path: str) -> bytes | None:
        resp = await self._file_response(run_id, path)
        if resp.status_code == 404:
            return None
        _raise_for_status(resp)
        return resp.content

    async def get_file(self, run_id: str, path: str) -> bytes:
        resp = await self._file_response(run_id, path)
        _raise_for_status(resp)
        return resp.content

    async def stream_file(self, run_id: str, path: str) -> HarnessFile:
        url = f"/runs/{_run_segment(run_id)}/files/{_file_path(path)}"
        resp = await self._get(url, stream=True)
        if not resp.is_success:
            await resp.aread()
            await resp.aclose()
            _raise_for_status(resp)
        length = resp.headers.get("content-length")
        size = int(length) if length and "content-encoding" not in resp.headers else None
        return HarnessFile(size=size, chunks=_response_chunks(resp))


def _pause_problem(
    pending: PendingInput, answer: AnswerInput | None, answers: dict[str, InputAnswer]
) -> str | None:
    if answer is None:
        return (
            "the agent asked its user a question, but this run was not started with "
            "user_input, so nobody can answer"
        )
    if pending.id not in answers and len(answers) == MAX_PAUSES:
        return f"the agent asked its user more than {MAX_PAUSES} times in one run"
    return None


def _run_segment(run_id: str) -> str:
    return quote(require_safe_run_id(run_id), safe="")


def _file_path(path: str) -> str:
    return "/".join(quote(segment, safe="") for segment in require_safe_path(path).split("/"))
