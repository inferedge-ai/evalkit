from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
from opentelemetry import trace
from opentelemetry.context import Context
from pydantic import BaseModel

from evalkit import version
from evalkit.client import connection, links, oidc
from evalkit.client.agents import HttpAgents
from evalkit.client.api import ApiRequestError, AsyncApi, SyncApi, encode
from evalkit.client.blob import HttpBlobStore
from evalkit.client.evaluators import HttpEvaluators
from evalkit.client.server_evaluators import HttpServerEvaluators
from evalkit.client.sessions import build_session_reader
from evalkit.client.store import HttpStore, local_holder
from evalkit.client.summary import summary_lines
from evalkit.client.sync import git_revision, resolve_dataset, sync_dataset
from evalkit.config import LocalConfig
from evalkit.contracts.atif import TrajectoryValidationError, validate_trajectory
from evalkit.contracts.conversation import ConversationSpec
from evalkit.contracts.enums import ExperimentStatus, RunStatus, TrajectoryStatus
from evalkit.contracts.settings import JudgeSettings, SimulatorSettings
from evalkit.core.agents import AgentDefinition, explicit
from evalkit.core.blob import trajectory_key
from evalkit.core.capabilities import sdk_capabilities
from evalkit.core.conversation.simulated import SimulatorSetup
from evalkit.core.conversation.trajectory_merge import align_turns, from_messages, messages_only
from evalkit.core.costmap import load_cost_map
from evalkit.core.python_eval import PythonEvaluator
from evalkit.core.runner import (
    EVALUATION_CONCURRENCY,
    ExperimentRequest,
    LeaseLost,
    RunnerDeps,
    ScoringFailed,
    case_title,
    check_inputs,
    check_judge_key,
    check_rescore_judge,
    evaluate_experiment,
    judge_key,
    judge_key_for,
    missing_local_keys,
    rescore_experiment,
    resolve_simulator,
    run_leased,
)
from evalkit.core.server_evaluators import judges_conversations
from evalkit.core.traces.check import render_check
from evalkit.core.traces.mapping import SDK_ROOT_ATTRIBUTE, TASK_SESSION_ATTRIBUTE
from evalkit.core.traces.poll import PollBudget, choose_poll_budget, poll_trajectory
from evalkit.core.traces.sessions import SessionReader
from evalkit.core.trajectory import TrajectoryView, backfill_step_costs, derive_metrics
from evalkit.core.workspace import Reference, parse_reference, parse_slug, slug
from evalkit.credentials import CredentialRegistry
from evalkit.sdk.binding import (
    Fixture,
    TaskSpec,
    arguments,
    call_task,
    ignores_model,
    inspect_task,
    takes_messages,
)
from evalkit.sdk.conversation import converse
from evalkit.sdk.outcome import Outcome
from evalkit.sdk.tracing import AGENT_ATTRIBUTE, CURRENT_AGENT, CURRENT_RUN
from evalkit.store.base import AgentRunRecord, CaseView, Experiment, Selection

ROOT_SPAN_NAME = "evalkit.run"
NO_SESSION_ERROR = (
    "evalkit recorded no run span (no tracer provider is set) and the task returned no "
    "session_id and takes no metadata, so evalkit cannot find this run's spans; pass "
    "metadata['session_id'] to the agent as its session id, or return RunResult(session_id=...)"
)
Task = Callable[..., Any]
Progress = Callable[[str], None]


class RunResult(BaseModel):
    """What a task can return instead of a plain answer.

    Attributes:
        answer: The agent's answer text.
        output: The agent's structured output.
        model: The model the agent used, recorded on the run.
        error: An error message. With no answer and no output the run is recorded
            as failed and gets no score; with one, the run is scored and keeps
            the message.
        session_id: The agent's own session id, when its spans do not continue the
            SDK's trace. The SDK reads the trajectory from that session.
        trajectory: An ATIF document to store as the trajectory, instead of building
            one from spans.
        ended: On a conversation case, True ends the conversation after this reply;
            ignored otherwise.
    """

    answer: str | None = None
    output: dict[str, Any] | None = None
    model: str | None = None
    error: str | None = None
    session_id: str | None = None
    trajectory: dict[str, Any] | None = None
    ended: bool = False


class RunSummary(BaseModel):
    """One run of an experiment.

    Attributes:
        case_id: The case.
        repetition: 1 for the first repetition, 2 for the second, and so on.
        status: `completed`, `failed`, `cancelled` or `timeout`.
        trajectory_status: `valid`, `partial`, `invalid` or `unavailable`, or `None`
            when no trajectory was read.
        session_id: The session the run's spans belong to.
        trajectory_note: Why the trajectory is partial or unavailable, or a note on a
            valid one whose mapping read no LLM or tool steps; `None` otherwise.
        url: The run's page in the web UI: the experiment's page for its case, or after
            a dry run the agent run's page; `None` when a dry run pushed its trajectory
            or has no session id, because the server then holds no run.
        invalid_reason: Why the run does not count: the simulated user or the stop judge
            of its conversation failed. It is not scored and `resume` runs it again.
            `None` for every other run.
    """

    case_id: str
    repetition: int
    status: str
    trajectory_status: str | None
    session_id: str | None
    trajectory_note: str | None = None
    url: str | None = None
    invalid_reason: str | None = None


class ExperimentResult(BaseModel):
    """The result of `run_experiment` or `evaluate_experiment`.

    Attributes:
        experiment_id: The experiment, or `None` after a dry run.
        url: The experiment's page in the web UI, or `None` after a dry run.
        runs: One entry per case and repetition.
    """

    experiment_id: int | None
    url: str | None
    runs: list[RunSummary]


def _config_search_starts() -> list[Path]:
    script = getattr(sys.modules["__main__"], "__file__", None)
    starts = [Path.cwd()]
    if script is not None and Path(script).parent.resolve() != Path.cwd().resolve():
        starts.append(Path(script).parent)
    return starts


async def _agent_definition(api: AsyncApi, agent: str, me: str) -> AgentDefinition:
    definition = await HttpAgents(api).get(explicit(parse_reference(agent, me)))
    if definition.harness_url is not None:
        raise ValueError(
            f"{definition.ref} has a harness_url, so evalkit drives it through its Harness API: "
            f"run it with `evalkit run <dataset> --agent {agent}`"
        )
    return definition


def _credentials(local: LocalConfig, me: str) -> CredentialRegistry:
    return CredentialRegistry(local.credentials, os.environ, home=me)


async def _check_evaluator_names(
    evaluators: Sequence[PythonEvaluator], api: AsyncApi, workspace: str
) -> None:
    remote = await HttpEvaluators(api).in_workspace(workspace)
    clashes = sorted({e.name for e in evaluators} & set(remote))
    if clashes:
        raise ValueError(
            f"python evaluator(s) {', '.join(clashes)} are also remote evaluators in @{workspace}"
        )


def _coerce(result: Any) -> RunResult:
    if isinstance(result, RunResult):
        return result
    if isinstance(result, str):
        return RunResult(answer=result)
    if isinstance(result, dict):
        return RunResult(output=result)
    raise TypeError(f"task returned {type(result).__name__}; return str, dict or RunResult")


def _root_attributes(
    run_id: str, exp_id: int | None, case: CaseView, repetition: int, turn: int | None
) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        "session.id": run_id,
        "evalkit.case_id": case.case_id,
        "evalkit.repetition": repetition,
    }
    if exp_id is not None:
        attributes["evalkit.experiment_id"] = exp_id
    if turn is not None:
        attributes["evalkit.turn"] = turn
    return attributes


async def _fixtures(blob: HttpBlobStore, case: CaseView) -> list[Fixture]:
    return [
        Fixture(name=file.key, path=await blob.fixture_path(file), context=file.context)
        for file in case.files
    ]


async def _flush(provider: Any) -> None:
    flush = getattr(provider, "force_flush", None)
    if flush is not None:
        await asyncio.to_thread(flush)


async def call_task_traced(
    task: Task,
    spec: TaskSpec,
    *,
    blob: HttpBlobStore,
    case: CaseView,
    repetition: int,
    exp_id: int | None,
    model: str | None,
    provider: Any,
    agent: str,
    messages: list[dict[str, str]] | None = None,
    turn: int | None = None,
    session: str | None = None,
) -> Outcome:
    run_id = session or str(uuid.uuid4())
    clock = time.monotonic()
    metadata: dict[str, Any] = {
        "session_id": run_id,
        "experiment_id": exp_id,
        "case_id": case.case_id,
        "repetition": repetition,
        "tags": case.split_tags,
    }
    if turn is not None:
        metadata["turn"] = turn
    files = await _fixtures(blob, case)
    args, kwargs = arguments(
        spec, input=case.input, files=files, model=model, metadata=metadata, messages=messages
    )
    attributes = _root_attributes(run_id, exp_id, case, repetition, turn)
    tracer = provider.get_tracer("evalkit.sdk")
    outcome = Outcome(run_id=run_id, started=datetime.now(UTC))
    token = CURRENT_RUN.set(attributes)
    recording = False
    try:
        with tracer.start_as_current_span(ROOT_SPAN_NAME, context=Context()) as span:
            recording = span.is_recording()
            if recording:
                outcome.span_id = format(span.get_span_context().span_id, "016x")
                outcome.started = _span_start(span) or outcome.started
                span.set_attributes(
                    {
                        **attributes,
                        SDK_ROOT_ATTRIBUTE: True,
                        "openinference.span.kind": "CHAIN",
                        "input.value": json.dumps(case.input),
                    }
                )
                if CURRENT_AGENT.get() is None:
                    span.set_attribute(AGENT_ATTRIBUTE, agent)
            try:
                result = _coerce(await call_task(task, args, kwargs))
            except Exception as exc:
                if isinstance(exc, TypeError) and str(exc).startswith("task returned"):
                    outcome.error = f"task protocol violation: {exc}"
                else:
                    text = str(exc)
                    outcome.error = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
            else:
                _apply(outcome, result)
                if recording and outcome.session_id is not None:
                    span.set_attributes(
                        {"session.id": str(outcome.session_id), TASK_SESSION_ATTRIBUTE: True}
                    )
                if recording and (outcome.answer is not None or outcome.output is not None):
                    span.set_attribute(
                        "output.value",
                        outcome.answer
                        if outcome.answer is not None
                        else json.dumps(outcome.output),
                    )
    finally:
        CURRENT_RUN.reset(token)
    outcome.wall_ms = int((time.monotonic() - clock) * 1000)
    await _flush(provider)
    if outcome.session_id is None and (recording or "metadata" in spec.params):
        outcome.session_id = run_id
    if outcome.session_id is None and outcome.trajectory is None and outcome.error is None:
        outcome.error = NO_SESSION_ERROR
        outcome.status = "failed"
    return outcome


async def run_case(
    task: Task,
    spec: TaskSpec,
    *,
    blob: HttpBlobStore,
    case: CaseView,
    repetition: int,
    exp_id: int | None,
    model: str | None,
    provider: Any,
    agent: str,
    session_trajectory: bool = False,
    simulator: SimulatorSetup | None = None,
) -> Outcome:
    if case.conversation is None:
        return await call_task_traced(
            task,
            spec,
            blob=blob,
            case=case,
            repetition=repetition,
            exp_id=exp_id,
            model=model,
            provider=provider,
            agent=agent,
        )
    session = str(uuid.uuid4())

    async def turn(messages: list[dict[str, str]], number: int) -> Outcome:
        return await call_task_traced(
            task,
            spec,
            blob=blob,
            case=case,
            repetition=repetition,
            exp_id=exp_id,
            model=model,
            provider=provider,
            agent=agent,
            messages=messages,
            turn=number,
            session=session,
        )

    conversation = ConversationSpec.model_validate(case.conversation)
    return await converse(
        turn,
        conversation,
        case.input,
        session=session,
        started=datetime.now(UTC),
        session_trajectory=session_trajectory,
        simulator=simulator,
    )


def check_conversation_task(spec: TaskSpec, cases: Sequence[CaseView]) -> None:
    chats = sorted(case.case_id for case in cases if case.conversation is not None)
    if chats and not takes_messages(spec):
        raise TypeError(
            f"conversation case(s) {', '.join(chats)} need a task with a `messages` parameter: "
            "evalkit passes the conversation so far as a list of {role, content} dicts"
        )


def _span_start(span: Any) -> datetime | None:
    start = getattr(span, "start_time", None)
    return None if start is None else datetime.fromtimestamp(start / 1e9, UTC)


def _apply(outcome: Outcome, result: RunResult) -> None:
    if result.answer is None and result.output is None and result.error is None:
        outcome.error = (
            "task protocol violation: RunResult carries neither answer, output nor error"
        )
        return
    outcome.answer = result.answer
    outcome.output = result.output
    outcome.model = result.model
    outcome.error = result.error
    has_result = result.answer is not None or result.output is not None
    outcome.status = "completed" if has_result else "failed"
    outcome.session_id = result.session_id
    outcome.trajectory = result.trajectory
    outcome.ended = result.ended


async def settle_and_record(
    deps: RunnerDeps,
    exp: Experiment,
    case: CaseView,
    repetition: int,
    outcome: Outcome,
    *,
    budget: PollBudget,
    model: str | None,
    poll_interval: float,
    holder: str | None = None,
    used_sessions: set[str] | None = None,
) -> RunSummary:
    if used_sessions is not None and outcome.session_id is not None:
        if outcome.session_id in used_sessions:
            outcome.error = (
                f"session id {outcome.session_id} was already used in experiment {exp.id}; "
                "each run needs its own session id"
            )
            outcome.status = "failed"
            outcome.invalid_reason = None
            outcome.session_id = None
            outcome.trajectory = None
        else:
            used_sessions.add(outcome.session_id)
    if outcome.session_id is not None:
        used = await deps.store.harness_run_id_used(exp.id, outcome.session_id)
        if used is not None:
            outcome.error = used
            outcome.status = "failed"
            outcome.invalid_reason = None
            outcome.session_id = None
            outcome.trajectory = None
    trajectory_doc: dict[str, Any] | None = None
    note: str | None = None
    status: str
    status = "unavailable"
    polled = False
    if outcome.reads_session:
        assert outcome.session_id is not None
        assert deps.sessions is not None
        trajectory_doc, status, note = await poll_trajectory(
            deps.sessions,
            exp.agent,
            outcome.session_id,
            budget.seconds,
            poll_interval=poll_interval,
            wait_setting=budget.setting,
            origin=budget.origin,
        )
        polled = trajectory_doc is not None
    if trajectory_doc is None and outcome.trajectory is not None:
        try:
            validate_trajectory(outcome.trajectory)
            trajectory_doc, note = outcome.trajectory, outcome.trajectory_note
            status = "valid" if note is None else "partial"
        except TrajectoryValidationError as exc:
            status, note = "invalid", "the pushed trajectory is not valid ATIF"
            deps.progress(f"run {case.case_id} #{repetition}: pushed trajectory invalid: {exc}")
    if trajectory_doc is None and outcome.turn_marks:
        messages = from_messages(outcome.turn_marks, outcome.session_id)
        trajectory_doc = messages.model_dump(mode="json", exclude_none=True)
        status = "unavailable"
        note = f"{note or 'no trajectory was recorded'}; only the messages are stored"
    key: str | None = None
    metrics: dict[str, Any] = {}
    if trajectory_doc is not None:
        trajectory = validate_trajectory(trajectory_doc)
        if polled and outcome.turn_marks:
            trajectory = align_turns(trajectory, outcome.turn_marks)
        backfill_step_costs(trajectory, load_cost_map(deps.cfg.cost_map), model or outcome.model)
        if status != "valid":
            trajectory.extra = {**(trajectory.extra or {}), "trajectory_status": status}
        key = trajectory_key(exp.agent_id, outcome.session_id or outcome.run_id)
        await deps.blob_store.put_object(
            key, json.dumps(trajectory.model_dump(exclude_none=True)).encode()
        )
        if not messages_only(trajectory):
            metrics = derive_metrics(TrajectoryView(trajectory), outcome.wall_ms).model_dump(
                exclude_none=True
            )
    metrics.setdefault("duration_ms", outcome.wall_ms)
    await deps.store.record_run(
        exp.id,
        case.case_id,
        repetition,
        AgentRunRecord(
            harness_run_id=outcome.session_id or outcome.run_id,
            status=RunStatus(outcome.status),
            answer=outcome.answer,
            output=outcome.output,
            error=outcome.error,
            started_at=outcome.started,
            ended_at=datetime.now(UTC),
            trajectory_key=key,
            trajectory_status=TrajectoryStatus(status),
            trajectory_note=note,
            metrics=metrics,
            title=case_title(case.input),
        ),
        invalid_reason=outcome.invalid_reason,
        conversation=outcome.conversation,
        holder=holder,
    )
    deps.progress(f"run {case.case_id} #{repetition} {outcome.status} (trajectory {status})")
    if note is not None:
        deps.progress(f"  {note}")
    return RunSummary(
        case_id=case.case_id,
        repetition=repetition,
        status=outcome.status,
        trajectory_status=status,
        session_id=outcome.session_id,
        trajectory_note=note,
        invalid_reason=outcome.invalid_reason,
    )


def _selection(case_ids: Sequence[str] | None, tags: Sequence[str] | None) -> Selection:
    if case_ids and tags:
        raise ValueError("pass case_ids or tags, not both")
    if case_ids:
        return Selection(case_ids=list(case_ids))
    if tags:
        return Selection(tags=list(tags))
    return Selection(all=True)


async def _username(api: AsyncApi, conn: connection.Connection, progress: Progress) -> str:
    me = (await api.get("/api/auth/me")).json()
    warning = connection.token_expiry_warning(conn, me.get("token_expires_at"), datetime.now(UTC))
    if warning is not None:
        progress(f"warning: {warning}")
    return str(me["username"])


def _note_how_to_finish(
    exc: Exception, exp_id: int, python_evaluators: Sequence[str], progress: Progress
) -> None:
    call = f"evalkit.sdk.evaluate_experiment(experiment_id={exp_id}"
    if python_evaluators:
        how = f"{call}, evaluators=[...]) passing {', '.join(python_evaluators)}"
    else:
        how = f"{call}) or `evalkit evaluate {exp_id}`"
    note = f"experiment {exp_id} is not fully scored; finish it with {how}"
    exc.add_note(note)
    progress(note)


async def _session_summary(api: AsyncApi, path: str, session_id: str) -> str:
    try:
        session = (await api.get(path, params={"esf": "true"})).json()
    except ApiRequestError as exc:
        if exc.status != 413:
            raise
        return f"  session {session_id}: {exc.detail}"
    kinds: dict[str, int] = {}
    for esf_span in session.get("esf") or []:
        kinds[esf_span["kind"]] = kinds.get(esf_span["kind"], 0) + 1
    version = session.get("mapping_version")
    summary = (
        f"  session {session_id}: {session['span_count']} spans "
        f"({', '.join(f'{k} {n}' for k, n in sorted(kinds.items())) or 'none'}), "
        f"mapping {f'v{version}' if version else 'built-in'}, "
        f"unmapped {', '.join(session.get('unmapped_attributes') or []) or 'none'}"
    )
    problems = [line for line in render_check(session)[0] if line.lstrip()[0] in "!✗"]
    return "\n".join([summary, *problems])


async def _report_session(
    api: AsyncApi,
    sessions: SessionReader,
    agent_slug: str,
    session_id: str,
    *,
    budget: PollBudget,
    progress: Progress,
    poll_interval: float,
) -> str:
    doc, status, note = await poll_trajectory(
        sessions,
        agent_slug,
        session_id,
        budget.seconds,
        poll_interval=poll_interval,
        wait_setting=budget.setting,
        origin=budget.origin,
    )
    session_path = f"/api/agents/{encode(agent_slug)}/sessions/{encode(session_id)}/trajectory"
    progress(await _session_summary(api, session_path, session_id))
    steps = len((doc or {}).get("steps") or [])
    progress(f"  trajectory: {status}, {steps} steps")
    if note is not None:
        progress(f"  {note}")
    return status


async def _dry_run(
    api: AsyncApi,
    local: LocalConfig,
    spec: TaskSpec,
    task: Task,
    *,
    dataset_ref: Reference,
    definition: AgentDefinition,
    me: str,
    selection: Selection,
    count: int,
    model: str | None,
    budget: PollBudget,
    provider: Any,
    progress: Progress,
    poll_interval: float,
    server_url: str,
) -> ExperimentResult:
    agent_ref = definition.reference
    store = HttpStore(api)
    cases = await store.cases_for(slug(dataset_ref), selection, agent=slug(agent_ref))
    played = sorted(case.case_id for case in cases if judges_conversations([case]))
    if played:
        progress(
            f"dry run skips {', '.join(played)}: their conversations need the experiment's judge"
        )
        cases = [case for case in cases if case.case_id not in played]
    check_inputs(slug(agent_ref), sdk_capabilities(definition), cases)
    cases = cases[:count]
    check_conversation_task(spec, cases)
    blob = HttpBlobStore(api, None)
    deps = RunnerDeps(
        cfg=local,
        store=store,
        blob_store=blob,
        agents=HttpAgents(api),
        evaluators=HttpEvaluators(api),
        credentials=_credentials(local, me),
        progress=progress,
        sessions=build_session_reader(api, definition),
    )
    settings = definition.settings
    if settings.trace_source is not None:
        progress(f"trajectories: imported from {settings.trace_source}, project {settings.project}")
    summaries: list[RunSummary] = []
    for case in cases:
        outcome = await run_case(
            task,
            spec,
            blob=blob,
            case=case,
            repetition=1,
            exp_id=None,
            model=model,
            provider=provider,
            agent=slug(agent_ref),
            session_trajectory=sdk_capabilities(definition).provides.session_trajectory,
        )
        progress(f"dry run {case.case_id}: {outcome.status}")
        progress(f"  answer: {outcome.answer if outcome.answer is not None else outcome.output}")
        if outcome.error:
            progress(f"  error: {outcome.error}")
        status: str | None = "unavailable"
        if outcome.reads_session:
            assert deps.sessions is not None and outcome.session_id is not None
            try:
                status = await _report_session(
                    api,
                    deps.sessions,
                    slug(agent_ref),
                    outcome.session_id,
                    budget=budget,
                    progress=progress,
                    poll_interval=poll_interval,
                )
            except ApiRequestError as exc:
                status = "unavailable"
                progress(f"  session {outcome.session_id}: trajectory read failed: {exc}")
        pushed = outcome.trajectory if status == "unavailable" else None
        if pushed is not None:
            status = "valid" if outcome.trajectory_note is None else "partial"
            progress(f"  pushed trajectory: {len(pushed.get('steps') or [])} steps")
            if outcome.trajectory_note is not None:
                progress(f"  {outcome.trajectory_note}")
        run_url = (
            links.build_agent_run_url(server_url, slug(agent_ref), outcome.session_id)
            if pushed is None and outcome.session_id is not None
            else None
        )
        if run_url is not None:
            progress(f"  link: {run_url}")
        summaries.append(
            RunSummary(
                case_id=case.case_id,
                repetition=1,
                status=outcome.status,
                trajectory_status=status,
                session_id=outcome.session_id,
                url=run_url,
            )
        )
    return ExperimentResult(experiment_id=None, url=None, runs=summaries)


async def arun_experiment(
    *,
    dataset: str,
    agent: str,
    task: Task,
    workspace: str | None = None,
    evaluators: Sequence[PythonEvaluator] = (),
    repetitions: int = 1,
    concurrency: int | None = None,
    case_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    model: str | None = None,
    resume: int | None = None,
    dry_run: bool | int = False,
    trajectory_wait_seconds: int | None = None,
    judge: JudgeSettings | None = None,
    simulator: SimulatorSettings | None = None,
    evaluation_concurrency: int = EVALUATION_CONCURRENCY,
    api_transport: httpx2.AsyncBaseTransport | None = None,
    custom_eval_transport: httpx2.AsyncBaseTransport | None = None,
    progress: Progress = print,
    poll_interval: float = 5.0,
    tracer_provider: Any = None,
) -> ExperimentResult:
    """The async form of `run_experiment`, for code already in an event loop (a notebook).

    Same arguments and result as `run_experiment`. The arguments after
    `evaluation_concurrency` exist for tests.
    """
    if resume is not None and simulator is not None:
        raise ValueError("simulator sets up a new experiment; a resumed one keeps its own")
    local = LocalConfig.find_or_default(_config_search_starts()).resolve_env(scoring=not dry_run)
    spec = inspect_task(task)
    if model is not None and ignores_model(spec):
        progress(
            f"warning: model={model} is recorded on the experiment, but the task has no `model` "
            "parameter, so the agent never sees it"
        )
    active = connection.active()
    connection.require_credentials(active)
    api = AsyncApi(active.url, oidc.build_auth(active), transport=api_transport)
    try:
        await api.require_same_version()
        me = await _username(api, active, progress)
        definition = await _agent_definition(api, agent, me)
        await _check_evaluator_names(evaluators, api, definition.workspace)
        dataset_ref = resolve_dataset(dataset, workspace, me)
        agent_ref = definition.reference
        budget = choose_poll_budget(definition.settings, trajectory_wait_seconds)
        provider = tracer_provider if tracer_provider is not None else trace.get_tracer_provider()
        on_disk = local.cases / dataset_ref.name
        own_dataset = dataset_ref.workspace == me and resume is None
        if own_dataset and not on_disk.is_dir():
            progress(
                f"no directory {on_disk}; running {slug(dataset_ref)} as the server holds it, "
                "without syncing. To sync it first, put its cases in that directory or set "
                "`cases:` in evalkit.yaml"
            )
        if own_dataset and on_disk.is_dir():
            await asyncio.to_thread(
                sync_dataset,
                SyncApi(active.url, oidc.build_auth(active)),
                on_disk,
                name=dataset_ref.name,
                workspace=me,
                revision=git_revision(on_disk),
                fixtures_dir=local.fixtures,
            )
        python_evaluators = {e.name: e for e in evaluators}
        if dry_run:
            return await _dry_run(
                api,
                local,
                spec,
                task,
                dataset_ref=dataset_ref,
                definition=definition,
                me=me,
                selection=_selection(case_ids, tags),
                count=int(dry_run),
                model=model,
                budget=budget,
                provider=provider,
                progress=progress,
                poll_interval=poll_interval,
                server_url=active.url,
            )
        store = HttpStore(api)
        holder = local_holder(me)
        credentials = _credentials(local, me)
        if resume is None:
            selected = await store.cases_for(
                slug(dataset_ref),
                _selection(case_ids, tags),
                agent=slug(agent_ref),
            )
            check_conversation_task(spec, selected)
            judge_key_for(judge, judge.api_key if judge else None, selected, plays_user=True)
            revision = git_revision(on_disk) if on_disk is not None and on_disk.is_dir() else None
            exp, dropped = await store.start_experiment(
                ExperimentRequest(
                    dataset=slug(dataset_ref),
                    agent=slug(agent_ref),
                    selection=_selection(case_ids, tags),
                    repetitions=repetitions,
                    model=model,
                    capabilities=sdk_capabilities(definition),
                    cases=revision,
                    evalkit_version=version.current(),
                    code_evaluators=sorted(python_evaluators) or None,
                    judge=judge,
                    simulator=simulator,
                    holder=holder,
                    trajectory_wait_seconds=trajectory_wait_seconds,
                )
            )
            for line in dropped.lines():
                progress(line)
        else:
            exp = await store.transition(resume, ExperimentStatus.RUNNING, holder)
        progress(f"experiment {exp.id}")
        blob = HttpBlobStore(api, exp.id)
        deps = RunnerDeps(
            cfg=local,
            store=store,
            blob_store=blob,
            agents=HttpAgents(api),
            evaluators=HttpEvaluators(api),
            credentials=credentials,
            custom_eval_transport=custom_eval_transport,
            progress=progress,
            sessions=build_session_reader(api, definition),
            python_evaluators=python_evaluators,
            evaluation_concurrency=evaluation_concurrency,
            server_evaluators=HttpServerEvaluators(api),
            judge_api_key=judge.api_key if judge else None,
        )
        cases = {case.case_id: case for case in await store.pinned_cases(exp.id)}
        check_conversation_task(spec, list(cases.values()))
        for line in await missing_local_keys(deps, definition, cases.values()):
            progress(line)
        judge_key(deps, exp.config.judge, cases.values(), plays_user=True)
        played_by = resolve_simulator(deps, exp, cases.values())
        slots = asyncio.Semaphore(max(concurrency or definition.settings.max_concurrent_runs, 1))
        summaries: list[RunSummary] = []
        used_sessions: set[str] = set()

        async def one(case: CaseView, repetition: int) -> None:
            async with slots:
                outcome = await run_case(
                    task,
                    spec,
                    blob=blob,
                    case=case,
                    repetition=repetition,
                    exp_id=exp.id,
                    model=model,
                    provider=provider,
                    agent=slug(agent_ref),
                    session_trajectory=sdk_capabilities(definition).provides.session_trajectory,
                    simulator=played_by,
                )
            summaries.append(
                await settle_and_record(
                    deps,
                    exp,
                    case,
                    repetition,
                    outcome,
                    budget=budget,
                    model=model,
                    poll_interval=poll_interval,
                    holder=holder,
                    used_sessions=used_sessions,
                )
            )

        async def work() -> None:
            await asyncio.gather(
                *(
                    one(cases[pending.case_id], pending.repetition)
                    for pending in await store.pending_runs(exp.id)
                )
            )
            await store.transition(exp.id, ExperimentStatus.EVALUATING, holder)
            await evaluate_experiment(deps, exp.id, holder)

        try:
            await run_leased(deps, exp.id, holder, work())
        except LeaseLost as exc:
            note = f"resume it with run_experiment(..., resume={exp.id})"
            exc.add_note(note)
            progress(f"{exc}; {note}")
            raise
        except (ScoringFailed, ApiRequestError, httpx2.TransportError) as exc:
            _note_how_to_finish(exc, exp.id, sorted(python_evaluators), progress)
            raise
        report = (await api.get(f"/api/experiments/{exp.id}/scorecard")).json()
        for line in summary_lines(report):
            progress(line)
        url = links.build_experiment_url(active.url, exp.id)
        progress(f"link: {url}")
        return ExperimentResult(
            experiment_id=exp.id,
            url=url,
            runs=[
                s.model_copy(
                    update={"url": links.build_eval_run_url(active.url, exp.id, s.case_id)}
                )
                for s in sorted(summaries, key=lambda s: (s.case_id, s.repetition))
            ],
        )
    finally:
        await api.aclose()


async def aevaluate_experiment(
    *,
    experiment_id: int,
    evaluators: Sequence[PythonEvaluator] = (),
    refetch_trajectories: bool = False,
    evaluation_concurrency: int = EVALUATION_CONCURRENCY,
    judge: JudgeSettings | None = None,
    api_transport: httpx2.AsyncBaseTransport | None = None,
    custom_eval_transport: httpx2.AsyncBaseTransport | None = None,
    progress: Progress = print,
) -> ExperimentResult:
    """The async form of `evaluate_experiment`, for code already in an event loop.

    Same arguments and result as `evaluate_experiment`. The arguments after
    `judge` exist for tests.
    """
    local = LocalConfig.find_or_default(_config_search_starts()).resolve_env(scoring=True)
    active = connection.active()
    connection.require_credentials(active)
    api = AsyncApi(active.url, oidc.build_auth(active), transport=api_transport)
    try:
        await api.require_same_version()
        store = HttpStore(api)
        exp = await store.get_experiment(experiment_id)
        check_rescore_judge(exp, judge)
        await _check_evaluator_names(evaluators, api, parse_slug(exp.agent).workspace)
        declared = set(exp.config.snapshot.code_evaluators)
        unknown = sorted({e.name for e in evaluators} - declared)
        if unknown:
            raise ValueError(
                f"python evaluators {', '.join(unknown)} were not part of experiment "
                f"{experiment_id} (declared: {sorted(declared) or 'none'})"
            )
        me = active.username or ""
        holder = local_holder(me)
        deps = RunnerDeps(
            cfg=local,
            store=store,
            blob_store=HttpBlobStore(api, experiment_id),
            agents=HttpAgents(api),
            evaluators=HttpEvaluators(api),
            credentials=_credentials(local, me),
            custom_eval_transport=custom_eval_transport,
            progress=progress,
            sessions=build_session_reader(api, await HttpAgents(api).get(exp.agent)),
            python_evaluators={e.name: e for e in evaluators},
            evaluation_concurrency=evaluation_concurrency,
            server_evaluators=HttpServerEvaluators(api),
            judge_api_key=judge.api_key if judge else None,
        )
        await check_judge_key(store, experiment_id, judge.api_key if judge else None)
        await store.transition(experiment_id, ExperimentStatus.EVALUATING, holder)
        try:
            await rescore_experiment(
                deps, experiment_id, holder, refetch_trajectories=refetch_trajectories
            )
        except (ScoringFailed, ApiRequestError, httpx2.TransportError) as exc:
            _note_how_to_finish(exc, experiment_id, sorted(declared), progress)
            raise
        runs = [
            RunSummary(
                case_id=r.case_id,
                repetition=r.repetition,
                status=r.agent_run.status.value,
                trajectory_status=r.agent_run.trajectory_status.value
                if r.agent_run.trajectory_status
                else None,
                session_id=r.agent_run.harness_run_id,
                url=links.build_eval_run_url(active.url, experiment_id, r.case_id),
                invalid_reason=r.invalid_reason,
            )
            for r in await store.run_details(experiment_id)
        ]
        url = links.build_experiment_url(active.url, experiment_id)
        progress(f"link: {url}")
        return ExperimentResult(
            experiment_id=experiment_id,
            url=url,
            runs=runs,
        )
    finally:
        await api.aclose()


def _loop_is_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def run_experiment(
    *,
    dataset: str,
    agent: str,
    task: Task,
    workspace: str | None = None,
    evaluators: Sequence[PythonEvaluator] = (),
    repetitions: int = 1,
    concurrency: int | None = None,
    case_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    model: str | None = None,
    resume: int | None = None,
    dry_run: bool | int = False,
    trajectory_wait_seconds: int | None = None,
    judge: JudgeSettings | None = None,
    simulator: SimulatorSettings | None = None,
    evaluation_concurrency: int = EVALUATION_CONCURRENCY,
) -> ExperimentResult:
    """Run an experiment: call `task` once per case and repetition, store the runs on
    the server and score them.

    Scoring uses the judge, the remote evaluators of the agent's workspace and the
    Python `evaluators` you pass. Reads `evalkit.yaml` (cases, fixtures, credentials)
    from the current directory or a parent, and the login from `evalkit login`. The
    file is optional: without it, cases are read from `evalkit/cases/<dataset>/` and
    fixtures from `evalkit/fixtures/` under the current directory, with no credentials.
    Prints the scorecard, then `link: <url>`, the experiment's page in the web UI.

    Args:
        dataset: The dataset to run. A bare name means your personal workspace; if it
            is also a directory under the cases root (`cases` in `evalkit.yaml`,
            `evalkit/cases` by default), it is synced first.
            `name@workspace` runs a shared dataset, every review state included.
        agent: The code-driven agent on the server that the runs belong to, created once
            with `evalkit agents create`. A bare name means your personal workspace.
        task: Your function, called once per case and repetition, sync or async. Its
            parameters bind by name from `input` (the case input), `files`
            (`list[Fixture]`), `model` and `metadata` (`session_id`, `experiment_id`,
            `case_id`, `repetition`, `tags`). A task with one parameter of another name
            receives the input. Return a `str` (the answer), a `dict` (the structured
            output) or a `RunResult`. A task that raises records a failed run.
        workspace: The workspace of `dataset` when it is a bare name.
        evaluators: Python evaluators made with `evaluator`. A case selects one by name
            under `evaluators.custom`, like an HTTP evaluator.
        repetitions: How many times each case runs.
        concurrency: How many tasks run at once. Defaults to the agent's
            `max_concurrent_runs`.
        case_ids: Run only these cases.
        tags: Run only the cases carrying any of these tags.
        model: Passed to the task's `model` parameter and recorded on the experiment.
        resume: An experiment id to resume: runs only the cases it has not finished.
        dry_run: `True` runs one case without creating an experiment and prints the
            answer and what the server made of the session; an int runs that many.
        trajectory_wait_seconds: How long to wait for a run's spans to settle into a
            trajectory. Defaults to the agent's setting.
        judge: The judge for LLM-graded built-in evaluators. Defaults to the server's
            default judge. `Judge(provider=...)` names an LLM provider configured on
            the server: they run on the server with its stored key.
            `Judge(base_url=..., api_key=...)` brings your own judge: they run on this
            machine. The key is never stored. A dataset with conversation cases where a
            judge plays the user or checks each turn needs
            `Judge(base_url=..., api_key=...)`: that judge is called from this machine.
        simulator: How the simulated user is played, as `Simulator(model=...,
            temperature=..., seed=...)`. Defaults to the judge's settings. Only for a
            new experiment: a resumed one keeps its own.
        evaluation_concurrency: How many runs are scored at once.

    Returns:
        The experiment id, its URL and one summary per run.

    Raises:
        RuntimeError: When called from a running event loop; await `arun_experiment`
            there instead.
    """
    if _loop_is_running():
        raise RuntimeError(
            "run_experiment cannot be called from a running event loop; "
            "await arun_experiment(...) instead"
        )
    return asyncio.run(
        arun_experiment(
            dataset=dataset,
            agent=agent,
            task=task,
            workspace=workspace,
            evaluators=evaluators,
            repetitions=repetitions,
            concurrency=concurrency,
            case_ids=case_ids,
            tags=tags,
            model=model,
            resume=resume,
            dry_run=dry_run,
            trajectory_wait_seconds=trajectory_wait_seconds,
            judge=judge,
            simulator=simulator,
            evaluation_concurrency=evaluation_concurrency,
        )
    )


def evaluate_experiment_sync(
    *,
    experiment_id: int,
    evaluators: Sequence[PythonEvaluator] = (),
    refetch_trajectories: bool = False,
    evaluation_concurrency: int = EVALUATION_CONCURRENCY,
    judge: JudgeSettings | None = None,
) -> ExperimentResult:
    """Re-score an experiment that used Python evaluators.

    `evalkit evaluate` refuses such experiments, because the evaluators live in your
    script; call this from the script instead. Exported as `evaluate_experiment`.
    Ends with `link: <url>`, the experiment's page in the web UI.

    Args:
        experiment_id: The experiment to re-score.
        evaluators: The Python evaluators the experiment ran with. Each must have been
            part of the experiment.
        refetch_trajectories: Read the trajectories of runs whose trajectory was
            `partial` or `unavailable` again before scoring.
        evaluation_concurrency: How many runs are scored at once.
        judge: The experiment's judge again, for an experiment that brought its own
            (`Judge(base_url=..., api_key=...)`): keys are never stored, so re-scoring
            asks for it again. It must be the judge the experiment recorded; a
            different judge is refused.

    Returns:
        The experiment id, its URL and one summary per run.

    Raises:
        RuntimeError: When called from a running event loop; await
            `aevaluate_experiment` there instead.
    """
    if _loop_is_running():
        raise RuntimeError(
            "evaluate_experiment cannot be called from a running event loop; "
            "await aevaluate_experiment(...) instead"
        )
    return asyncio.run(
        aevaluate_experiment(
            experiment_id=experiment_id,
            evaluators=evaluators,
            refetch_trajectories=refetch_trajectories,
            evaluation_concurrency=evaluation_concurrency,
            judge=judge,
        )
    )
