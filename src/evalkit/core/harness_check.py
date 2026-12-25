"""Live verification of a client's Harness API implementation.

Runs the spec's checks and returns a per-capability pass/fail table:
capabilities shape, the probe input against the declared input_schema, a
trivial run to a terminal status (carrying one input file where accepted),
trajectory ATIF validation, then workspace files / run listing / a two-turn
conversation / stop / cleanup where declared.
"""

from datetime import UTC, datetime, timedelta

import httpx2
from pydantic import ValidationError

from evalkit.contracts.atif import TrajectoryValidationError, subagent_link_warnings
from evalkit.contracts.harness import (
    Capabilities,
    ConversationMessage,
    FileRef,
    RunConversation,
    RunListParams,
    RunMetadata,
    RunStatus,
    answer_text,
    input_errors,
)
from evalkit.core.agents import AgentDefinition
from evalkit.core.blob import BlobStore
from evalkit.core.harness import HarnessClient, RunTimeout
from evalkit.core.paths import UnsafePathError
from evalkit.core.traces.poll import HARNESS_HINT, choose_poll_budget, poll_trajectory
from evalkit.core.traces.sessions import SessionReader

CHECK_INPUT = {"question": "Hi. Reply with one word."}
CHECK_FILE = ("evalkit-check.txt", b"evalkit harness check\n")
CHECK_FILE_CONTEXT = "A one-line text file evalkit attaches to its harness check."
CHECK_BLOB_KEY = "checks/evalkit-check.txt"
IGNORES_TIME_FILTER = "ignores since/until; evalkit filters the runs itself"
CHECK_TURNS = ("Hi. Reply with one word.", "Thanks. Reply with one more word.")


class ConversationCheckFailed(Exception):
    pass


def _entry(status: str, detail: str) -> dict:
    return {"status": status, "detail": detail}


async def check_harness(
    agent: AgentDefinition,
    api_key: str | None,
    blob_store: BlobStore,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    sessions: SessionReader | None = None,
    agent_slug: str | None = None,
) -> dict[str, dict]:
    client = HarnessClient(agent, api_key, transport=transport)
    report: dict[str, dict] = {}
    started: list[str] = []
    try:
        try:
            caps = await client.capabilities()
            detail = f"contract_version={caps.contract_version} agent={caps.agent}"
            if caps.revision:
                rev = caps.revision[:8]
                detail += f" revision={rev}"
                if caps.branch:
                    detail += f" branch={caps.branch}"
            report["capabilities"] = _entry("pass", detail)
        except (httpx2.HTTPError, ValueError) as exc:
            report["capabilities"] = _entry("fail", str(exc))
            return report

        probe = caps.check_input or CHECK_INPUT
        schema_name = "input_schema" if caps.input_schema else "the default input schema"
        if caps.check_input is not None:
            report["input_schema"] = _entry("pass", f"check_input valid against {schema_name}")
        elif errors := input_errors(caps.effective_input_schema, CHECK_INPUT):
            report["input_schema"] = _entry(
                "fail",
                f"default probe {CHECK_INPUT} fails input_schema ({errors[0]}); "
                "declare check_input",
            )
        else:
            report["input_schema"] = _entry("pass", f"default probe valid against {schema_name}")

        input_files: list[tuple[str, bytes]] | None = None
        input_refs: list[FileRef] | None = None
        if caps.accepts.file_urls:
            await blob_store.put_object(CHECK_BLOB_KEY, CHECK_FILE[1])
            input_refs = [
                FileRef(
                    name=CHECK_FILE[0],
                    url=await blob_store.object_url(CHECK_BLOB_KEY),
                    context=CHECK_FILE_CONTEXT,
                )
            ]
        elif caps.accepts.files:
            input_files = [CHECK_FILE]
            input_refs = [FileRef(name=CHECK_FILE[0], context=CHECK_FILE_CONTEXT)]
        run_id: str | None = None
        try:
            run_id = await client.start_run(probe, files=input_files, file_refs=input_refs)
            status = await client.poll_until_terminal(run_id)
            carried = [
                kind
                for kind, value in (("an answer", status.answer), ("an output", status.output))
                if value
            ]
            if status.status == "completed" and carried:
                report["run"] = _entry(
                    "pass", f"run {run_id} completed with {' and '.join(carried)}"
                )
            else:
                report["run"] = _entry("fail", f"run ended {status.status}, error={status.error}")
        except (httpx2.HTTPError, RunTimeout) as exc:
            report["run"] = _entry("fail", str(exc))
        except ValidationError as exc:
            report["run"] = _entry("fail", f"harness protocol violation: {exc.errors()[0]['msg']}")
        except UnsafePathError:
            report["run"] = _entry("fail", f"run id {run_id!r} must be one plain path segment")
            run_id = None
        except ValueError as exc:
            report["run"] = _entry("fail", f"harness answered with a body that is not JSON: {exc}")

        if run_id is not None:
            started.append(run_id)

        if not caps.accepts.file_input:
            report["files"] = _entry("skipped", "accepts.files=false, accepts.file_urls=false")
        elif run_id is None:
            report["files"] = _entry("fail", report["run"]["detail"])
        elif caps.accepts.file_urls:
            report["files"] = _entry("pass", f"{CHECK_FILE[0]} fetched by url")
        else:
            report["files"] = _entry("pass", f"{CHECK_FILE[0]} accepted on the run request")

        if agent.is_otel:
            report["trajectory"] = _entry("pass", "from traces")
            if run_id is None:
                report["session"] = _entry("fail", "no run to poll a session for")
            elif sessions is None:
                report["session"] = _entry("skipped", "no session reader for this check")
            else:
                budget = choose_poll_budget(agent.settings)
                doc, session_status, _ = await poll_trajectory(
                    sessions,
                    agent_slug or agent.ref,
                    run_id,
                    budget.seconds,
                    wait_setting=budget.setting,
                    origin=budget.origin,
                    hint=HARNESS_HINT,
                )
                session = await sessions.trajectory(agent_slug or agent.ref, run_id)
                detail = f"{session_status}: session {run_id}, {session.span_count} spans"
                if doc is not None:
                    detail += f", {len(doc.get('steps') or [])} steps"
                report["session"] = _entry(
                    {"valid": "pass", "partial": "warn"}.get(session_status, "fail"), detail
                )
        elif not caps.provides.trajectory:
            report["trajectory"] = _entry("skipped", "provides.trajectory=false")
        elif run_id is None:
            report["trajectory"] = _entry("fail", "no run to fetch a trajectory for")
        else:
            try:
                trajectory = await client.trajectory(run_id)
                detail = f"valid {trajectory.schema_version} with {len(trajectory.steps)} steps"
                warnings = subagent_link_warnings(trajectory)
                report["trajectory"] = (
                    _entry("warn", "; ".join([detail, *warnings]))
                    if warnings
                    else _entry("pass", detail)
                )
            except (httpx2.HTTPError, TrajectoryValidationError) as exc:
                report["trajectory"] = _entry("fail", str(exc))

        if not caps.provides.workspace:
            report["workspace"] = _entry("skipped", "provides.workspace=false")
        elif run_id is None:
            report["workspace"] = _entry("fail", "no run to list files for")
        else:
            try:
                files = await client.list_files(run_id)
                report["workspace"] = _entry("pass", f"{len(files.files)} file(s) listed")
            except httpx2.HTTPError as exc:
                report["workspace"] = _entry("fail", str(exc))

        if not caps.provides.run_listing:
            report["run_listing"] = _entry("skipped", "provides.run_listing=false")
        else:
            try:
                runs = await client.list_runs(RunListParams(limit=5))
                future = await client.list_runs(
                    RunListParams(limit=5, since=datetime.now(UTC) + timedelta(days=1))
                )
                report["run_listing"] = (
                    _entry("warn", f"total={runs.total}; {IGNORES_TIME_FILTER}")
                    if future.runs
                    else _entry("pass", f"total={runs.total}")
                )
            except httpx2.HTTPError as exc:
                report["run_listing"] = _entry("fail", str(exc))

        report["conversation"] = await _check_conversation(client, caps, probe, started)

        if not caps.accepts.stop:
            report["stop"] = _entry("skipped", "accepts.stop=false")
        else:
            try:
                stop_run_id = await client.start_run(probe)
                started.append(stop_run_id)
                await client.stop(stop_run_id)
                report["stop"] = _entry("pass", f"run {stop_run_id} stopped")
            except (httpx2.HTTPError, UnsafePathError) as exc:
                report["stop"] = _entry("fail", str(exc))

        report["cleanup"] = await _check_cleanup(client, caps, started)
    finally:
        await client.aclose()
    return report


async def _check_cleanup(client: HarnessClient, caps: Capabilities, started: list[str]) -> dict:
    if not caps.accepts.cleanup:
        return _entry("skipped", "accepts.cleanup=false")
    if not started:
        return _entry("fail", "no run to clean up")
    failures: list[str] = []
    for run_id in [*started, started[0]]:
        try:
            await client.poll_until_terminal(run_id)
            await client.cleanup(run_id)
        except (httpx2.HTTPError, RunTimeout, UnsafePathError, ValueError) as exc:
            failures.append(f"run {run_id}: {exc}")
    if failures:
        return _entry("fail", "; ".join(failures))
    return _entry("pass", f"{len(started)} run(s) cleaned up, run {started[0]} twice")


async def _check_conversation(
    client: HarnessClient, caps: Capabilities, probe: dict, started: list[str]
) -> dict:
    if not caps.accepts.conversation:
        return _entry("skipped", "accepts.conversation=false")
    if not caps.provides.trajectory:
        return _entry("fail", "accepts.conversation=true but provides.trajectory=false")
    try:
        return await _two_turns(client, caps, probe, started)
    except ConversationCheckFailed as exc:
        return _entry("fail", str(exc))
    except (httpx2.HTTPError, RunTimeout, UnsafePathError, TrajectoryValidationError) as exc:
        return _entry("fail", str(exc))
    except ValidationError as exc:
        return _entry("fail", f"harness protocol violation: {exc.errors()[0]['msg']}")
    except ValueError as exc:
        return _entry("fail", f"harness answered with a body that is not JSON: {exc}")


async def _two_turns(
    client: HarnessClient, caps: Capabilities, probe: dict, started: list[str]
) -> dict:
    messages = [ConversationMessage(role="user", content=CHECK_TURNS[0])]
    first = await client.create_run(
        probe, metadata=RunMetadata(turn=1), conversation=RunConversation(messages=messages)
    )
    started.append(first.run_id)
    if first.session_id is None:
        raise ConversationCheckFailed("turn 1 returned no session_id")
    first_status = _completed(1, await client.poll_until_terminal(first.run_id))
    messages = [
        *messages,
        ConversationMessage(
            role="assistant", content=answer_text(first_status.answer, first_status.output)
        ),
        ConversationMessage(role="user", content=CHECK_TURNS[1]),
    ]
    second = await client.create_run(
        probe,
        metadata=RunMetadata(turn=2),
        conversation=RunConversation(session_id=first.session_id, messages=messages),
    )
    started.append(second.run_id)
    if second.run_id == first.run_id:
        raise ConversationCheckFailed(
            f"turn 2 reused run id {first.run_id}; each turn needs its own"
        )
    if second.session_id != first.session_id:
        raise ConversationCheckFailed(
            f"turn 2 returned session_id {second.session_id!r}, not {first.session_id!r}"
        )
    second_status = _completed(2, await client.poll_until_terminal(second.run_id))
    detail = f"session {first.session_id}: runs {first.run_id} and {second.run_id} completed"
    warnings: list[str] = []
    if second_status.model != first_status.model:
        warnings.append(f"model changed from {first_status.model} to {second_status.model}")
    if caps.provides.session_trajectory:
        trajectory = await client.trajectory(second.run_id)
        user_steps = sum(1 for step in trajectory.steps if step.source == "user")
        if user_steps < 2:
            warnings.append(
                f"provides.session_trajectory=true but turn 2's trajectory has "
                f"{user_steps} user step(s)"
            )
    if warnings:
        return _entry("warn", "; ".join([detail, *warnings]))
    return _entry("pass", detail)


def _completed(turn: int, status: RunStatus) -> RunStatus:
    if status.status != "completed":
        raise ConversationCheckFailed(f"turn {turn} ended {status.status}, error={status.error}")
    if status.answer is None and not status.output:
        raise ConversationCheckFailed(f"turn {turn} completed with no answer or output")
    return status
