"""The experiment runner: `prepare_experiment` pins the selection and creates
the record (server only; it needs the review state), then `drive_experiment`
(phase 1: task runs) and `evaluate_experiment` (phase 2: scoring) run
anywhere a `Store` and a `BlobStore` are available. Both phases are idempotent so
a failed experiment resumes instead of restarting.

Phase 1 fans agent runs out to the harness under a concurrency cap, persists
each trajectory and the run's artifacts to the blob store at completion, and
records the run. Phase 2 walks recorded runs and executes configured
built-ins, configured custom evaluators, and every gauge, publishing evaluation
rows to the store. The runner holds a lease on the experiment throughout and
renews it while it works.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import IO, Any, Literal, Protocol

import httpx2
from pydantic import BaseModel, Field, ValidationError

from evalkit.config import RunnerConfig
from evalkit.contracts.atif import Trajectory, TrajectoryValidationError, validate_trajectory
from evalkit.contracts.conversation import ConversationSpec
from evalkit.contracts.custom_evaluator import EvalCase, ScoreItem
from evalkit.contracts.enums import (
    EvaluationSource,
    ExperimentStatus,
    RunStatus,
    ScoredOn,
    TrajectoryStatus,
)
from evalkit.contracts.harness import (
    Capabilities,
    FileRef,
    RunMetadata,
    input_errors,
)
from evalkit.contracts.settings import JudgeSettings, SimulatorSettings
from evalkit.core.agent_runs import build_agent_run, shorten_title, store_trajectory
from evalkit.core.agents import AgentDefinition, AgentLookup, explicit
from evalkit.core.blob import (
    BlobStore,
    artifact_key,
    fixture_blob_key,
    workspace_key,
)
from evalkit.core.capabilities import (
    SDK_CONTRACT_VERSION,
    supports_conversation,
    traced_capabilities,
)
from evalkit.core.conversation.harness_run import converse_on_harness
from evalkit.core.conversation.simulated import SimulatorSetup
from evalkit.core.conversation.stored_turns import stored_marks
from evalkit.core.conversation.trajectory_merge import align_turns
from evalkit.core.costmap import load_cost_map
from evalkit.core.custom_eval import EvalError, score_with_custom_evaluator
from evalkit.core.errors import error_text
from evalkit.core.evaluators.base import (
    BUILTIN_EVALUATORS,
    EvalContext,
    execute,
    neutral_skip,
)
from evalkit.core.harness import HarnessClient, RunTimeout
from evalkit.core.paths import is_safe_path
from evalkit.core.python_eval import (
    EvaluatorJudge,
    PythonEvaluator,
    score_with_python_evaluator,
)
from evalkit.core.remote_evaluators import EvaluatorLookup, RemoteEvaluator
from evalkit.core.scoring import (
    REFETCHABLE,
    build_context,
    evaluation_rows,
    run_gauges,
    stored_trajectory_doc,
)
from evalkit.core.server_evaluators import (
    NEEDS_SERVER_JUDGE,
    NO_EXTENSION_EVALUATORS,
    ExtensionEvaluatorInfo,
    Location,
    ServerEvaluators,
    ServerScore,
    configured_builtins,
    judges_conversations,
    judging_extension_evaluators,
    needs_judge,
    resolve_location,
)
from evalkit.core.traces.poll import HARNESS_HINT, TASK_HINT, choose_poll_budget, poll_trajectory
from evalkit.core.traces.sessions import SessionReader
from evalkit.core.trajectory import (
    TrajectoryView,
)
from evalkit.core.turn_view import UserFacingTools
from evalkit.core.workspace import parse_slug
from evalkit.credentials import KeySource
from evalkit.store.base import (
    CaseView,
    DatasetRow,
    EvaluationRow,
    Experiment,
    ExperimentConfig,
    ExperimentSnapshot,
    GitRevision,
    NewExperiment,
    PinnedVersion,
    RunForScoring,
    ScoreRow,
    Selection,
    Store,
)

LOGGER = logging.getLogger(__name__)

LEASE_SECONDS = 60
EVALUATION_CONCURRENCY = 16
RENEW_EVERY_SECONDS = 15
ACTIVE = frozenset({ExperimentStatus.RUNNING, ExperimentStatus.EVALUATING})
ALLOWED: frozenset[tuple[ExperimentStatus | None, ExperimentStatus]] = frozenset(
    {
        (None, ExperimentStatus.RUNNING),
        (ExperimentStatus.RUNNING, ExperimentStatus.EVALUATING),
        (ExperimentStatus.EVALUATING, ExperimentStatus.COMPLETED),
        (ExperimentStatus.RUNNING, ExperimentStatus.FAILED),
        (ExperimentStatus.EVALUATING, ExperimentStatus.FAILED),
        (ExperimentStatus.FAILED, ExperimentStatus.RUNNING),
        (ExperimentStatus.COMPLETED, ExperimentStatus.RUNNING),
        (ExperimentStatus.COMPLETED, ExperimentStatus.EVALUATING),
        (ExperimentStatus.FAILED, ExperimentStatus.EVALUATING),
    }
)


class ExperimentRequest(BaseModel):
    dataset: str
    agent: str
    selection: Selection = Selection(all=True)
    repetitions: int = 1
    model: str | None = None
    capabilities: Capabilities | None = None
    cases: GitRevision | None = None
    evalkit_version: str | None = None
    code_evaluators: list[str] | None = None
    judge: JudgeSettings | None = None
    simulator: SimulatorSettings | None = None
    holder: str | None = None
    trajectory_wait_seconds: int | None = None
    evaluation_concurrency: int | None = Field(default=None, ge=1)


def _no_progress(message: str) -> None:
    return None


class AgentKeySource(Protocol):
    async def agent_key(self, agent: AgentDefinition) -> str | None: ...


@dataclass
class RunnerDeps:
    cfg: RunnerConfig
    store: Store
    blob_store: BlobStore
    agents: AgentLookup
    evaluators: EvaluatorLookup
    credentials: KeySource
    harness_transport: httpx2.AsyncBaseTransport | None = None
    custom_eval_transport: httpx2.AsyncBaseTransport | None = None
    progress: Callable[[str], None] = _no_progress
    sessions: SessionReader | None = None
    python_evaluators: dict[str, PythonEvaluator] = field(default_factory=dict)
    extension_evaluators: Mapping[str, PythonEvaluator] = field(default_factory=dict)
    agent_keys: AgentKeySource | None = None
    evaluation_concurrency: int = EVALUATION_CONCURRENCY
    server_evaluators: ServerEvaluators | None = None
    scored_on: ScoredOn = ScoredOn.LOCAL
    judge_api_key: str | None = None


class ExperimentFactory(Protocol):
    async def dataset(self, ref: str) -> DatasetRow: ...

    async def cases_for(
        self, dataset: str, selection: Selection, *, agent: str | None
    ) -> list[CaseView]: ...

    async def create_experiment(self, req: NewExperiment) -> Experiment: ...


async def _spool_fixtures(
    deps: RunnerDeps, case: CaseView, stack: ExitStack
) -> list[tuple[str, IO[bytes]]]:
    files: list[tuple[str, IO[bytes]]] = []
    for file in case.files:
        spool = stack.enter_context(tempfile.TemporaryFile())
        blob = await deps.blob_store.get_stream(fixture_blob_key(file.sha256))
        async for chunk in blob.chunks:
            await asyncio.to_thread(spool.write, chunk)
        spool.seek(0)
        files.append((file.key, spool))
    return files


async def _fixture_refs(deps: RunnerDeps, case: CaseView, *, with_urls: bool) -> list[FileRef]:
    return [
        FileRef(
            name=file.key,
            url=await deps.blob_store.object_url(fixture_blob_key(file.sha256))
            if with_urls
            else None,
            context=file.context,
        )
        for file in case.files
    ]


class AgentArchived(ValueError):
    def __init__(self, ref: str):
        super().__init__(f"agent {ref} is archived")


class MissingJudgeKey(ValueError):
    def __init__(self, base_url: str):
        super().__init__(
            f"your judge at {base_url} needs its API key: pass --judge-api-key-env NAME "
            "(CLI) or Judge(base_url=..., api_key=...) (SDK)"
        )


class NoJudge(ValueError):
    def __init__(self) -> None:
        super().__init__(
            "no judge: a selected case uses a judge-using evaluator or a simulated user, and "
            "the server has no default judge; pass a judge, or an admin sets one with "
            "evalkit judge-default set"
        )


class NeedsServerJudge(ValueError):
    def __init__(self, evaluator: str):
        super().__init__(NEEDS_SERVER_JUDGE.format(name=evaluator))


class NeedsOwnConversationJudge(ValueError):
    def __init__(self) -> None:
        super().__init__(
            "this dataset has conversation cases where a judge plays the user or checks each "
            "turn; a run your machine drives calls that judge itself, so bring one: pass "
            "--judge-base-url and --judge-api-key-env, or Judge(base_url=..., api_key=...)"
        )


class NothingRunnable(ValueError):
    def __init__(self, dataset: str, dropped: DroppedCases):
        reason = "; ".join(dropped.lines()) or "no cases match the selection"
        super().__init__(f"nothing to run in {dataset}: {reason}")


class InvalidCaseInputs(Exception):
    def __init__(self, agent: str, bad: dict[str, str], *, default_schema: bool = False):
        self.agent = agent
        self.bad = bad
        lines = "\n".join(f"  {case_id}: {error}" for case_id, error in sorted(bad.items()))
        message = f"{len(bad)} case input(s) fail agent {agent}'s input_schema:\n{lines}"
        if default_schema:
            message += (
                f"\n{agent} has the default input schema (a required string question); "
                f"set its own with evalkit agents edit {agent} --input-schema <file>"
            )
        super().__init__(message)


class LeaseLost(ValueError):
    def __init__(self, exp_id: int):
        self.exp_id = exp_id
        super().__init__(
            f"experiment {exp_id} was taken over by another runner or marked failed; "
            f"check it with evalkit status {exp_id}, then resume it"
        )


class ScoringFailed(Exception):
    def __init__(self, exp_id: int, failed: int, scored: int, first: BaseException):
        self.exp_id = exp_id
        super().__init__(
            f"scoring failed for {failed} of {failed + scored} runs of experiment {exp_id}; "
            f"first error: {error_text(first)}"
        )


def case_title(case_input: object) -> str | None:
    question = case_input.get("question") if isinstance(case_input, dict) else None
    return shorten_title(question) if isinstance(question, str) else None


async def _persist_artifacts(
    deps: RunnerDeps,
    client: HarnessClient,
    harness_run_id: str,
    refs: list[dict],
) -> None:
    for ref in refs:
        path = ref.get("path")
        if not path:
            continue
        if not is_safe_path(path):
            LOGGER.warning(
                "artifact %s for run %s has an unsafe path; skipped", path, harness_run_id
            )
            continue
        try:
            data = await client.get_file(harness_run_id, path)
        except httpx2.HTTPError as exc:
            LOGGER.warning("artifact %s for run %s unavailable: %s", path, harness_run_id, exc)
            continue
        await deps.blob_store.put_object(artifact_key(client.agent.id, harness_run_id, path), data)


async def _clean_up(client: HarnessClient, harness_run_id: str) -> None:
    try:
        await client.cleanup(harness_run_id)
    except httpx2.HTTPError as exc:
        LOGGER.warning("cleanup of run %s failed: %r", harness_run_id, exc)


async def _persist_workspace_tree(
    deps: RunnerDeps, client: HarnessClient, harness_run_id: str
) -> None:
    try:
        tree = await client.list_files(harness_run_id)
    except httpx2.HTTPError as exc:
        LOGGER.warning("workspace tree for run %s unavailable: %s", harness_run_id, exc)
        return
    await deps.blob_store.put_object(
        workspace_key(client.agent.id, harness_run_id), tree.model_dump_json().encode()
    )


@dataclass
class DrivenRun:
    case: CaseView
    repetition: int
    started: datetime
    harness_run_id: str
    session_id: str | None = None
    answer: str | None = None
    output: dict | None = None
    error: str | None = None
    invalid_reason: str | None = None
    conversation: dict | None = None
    run_status: RunStatus = RunStatus.FAILED
    metrics: dict = field(default_factory=dict)
    reported_model: str | None = None
    trajectory: Trajectory | None = None
    trajectory_status: TrajectoryStatus | None = None
    trajectory_note: str | None = None
    wall_ms: int = 0


async def _drive_one(
    deps: RunnerDeps,
    exp: Experiment,
    client: HarnessClient,
    caps: Capabilities,
    case: CaseView,
    repetition: int,
    model: str | None,
    simulator: SimulatorSetup | None = None,
) -> DrivenRun:
    if case.conversation is not None:
        return await _drive_conversation(
            deps, exp, client, caps, case, repetition, model, case.conversation, simulator
        )
    started = datetime.now(UTC)
    clock = time.monotonic()
    file_refs: list[FileRef] | None = None
    if case.files:
        file_refs = await _fixture_refs(deps, case, with_urls=caps.accepts.file_urls)
    with ExitStack() as stack:
        files = (
            await _spool_fixtures(deps, case, stack)
            if case.files and not caps.accepts.file_urls
            else None
        )
        harness_run_id = await client.start_run(
            case.input,
            files=files,
            file_refs=file_refs,
            model=model,
            metadata=RunMetadata(
                experiment_id=str(exp.id), case_id=case.case_id, repetition=repetition
            ),
        )
    driven = DrivenRun(
        case=case, repetition=repetition, started=started, harness_run_id=harness_run_id
    )
    try:
        status = await client.poll_until_terminal(harness_run_id)
        driven.answer = status.answer
        driven.output = status.output
        driven.error = status.error
        driven.run_status = RunStatus(status.status)
        driven.reported_model = status.model
        if status.status != "completed" and driven.error is None:
            driven.error = f"run ended with status {status.status}"
        if status.artifacts:
            driven.metrics["artifacts"] = [
                a.model_dump(exclude_none=True) for a in status.artifacts
            ]
    except RunTimeout:
        driven.run_status = RunStatus.TIMEOUT
        driven.error = f"run timed out after {client.agent.settings.run_timeout_seconds}s"
    except ValidationError as exc:
        driven.error = f"harness protocol violation: {exc.errors()[0]['msg']}"
    driven.wall_ms = int((time.monotonic() - clock) * 1000)
    fetch = not client.agent.is_otel and caps.provides.trajectory
    if fetch and driven.error != "cancelled":
        try:
            driven.trajectory = await client.trajectory(harness_run_id)
            driven.trajectory_status = TrajectoryStatus.VALID
        except TrajectoryValidationError as exc:
            driven.trajectory_status = TrajectoryStatus.INVALID
            LOGGER.warning("trajectory for run %s failed ATIF validation: %s", harness_run_id, exc)
        except httpx2.HTTPError as exc:
            driven.trajectory_status = TrajectoryStatus.UNAVAILABLE
            LOGGER.warning("trajectory fetch for run %s failed: %s", harness_run_id, exc)
    return driven


async def _drive_conversation(
    deps: RunnerDeps,
    exp: Experiment,
    client: HarnessClient,
    caps: Capabilities,
    case: CaseView,
    repetition: int,
    model: str | None,
    conversation: dict,
    simulator: SimulatorSetup | None,
) -> DrivenRun:
    started = datetime.now(UTC)
    file_refs = (
        await _fixture_refs(deps, case, with_urls=caps.accepts.file_urls) if case.files else None
    )
    with ExitStack() as stack:
        files = (
            await _spool_fixtures(deps, case, stack)
            if case.files and not caps.accepts.file_urls
            else None
        )
        talk = await converse_on_harness(
            client,
            caps,
            conversation,
            input=case.input,
            files=files,
            file_refs=file_refs,
            model=model,
            metadata=RunMetadata(
                experiment_id=str(exp.id), case_id=case.case_id, repetition=repetition
            ),
            simulator=simulator,
        )
    return DrivenRun(
        case=case,
        repetition=repetition,
        started=started,
        harness_run_id=talk.harness_run_id,
        session_id=talk.session_id,
        answer=talk.answer,
        output=talk.output,
        error=talk.error,
        invalid_reason=talk.invalid_reason,
        conversation=talk.conversation,
        run_status=talk.status,
        metrics=talk.metrics,
        reported_model=talk.model,
        trajectory=talk.trajectory,
        trajectory_status=talk.trajectory_status,
        trajectory_note=talk.trajectory_note,
        wall_ms=talk.wall_ms,
    )


def reused_run_id(harness_run_id: str) -> str:
    return f"{harness_run_id}#reused-{uuid.uuid4().hex[:12]}"


async def _record_one(
    deps: RunnerDeps,
    exp: Experiment,
    client: HarnessClient,
    caps: Capabilities,
    driven: DrivenRun,
    holder: str | None,
    sessions: set[str],
) -> str | None:
    agent = client.agent
    used = await _used_id(deps, exp, driven, sessions)
    if used is not None:
        driven.harness_run_id = reused_run_id(driven.harness_run_id)
        driven.session_id = None
        driven.run_status = RunStatus.FAILED
        driven.error = used
        driven.invalid_reason = None
        driven.trajectory = None
        driven.trajectory_status = TrajectoryStatus.UNAVAILABLE
        driven.metrics.pop("artifacts", None)
    elif agent.is_otel and driven.error != "cancelled":
        if deps.sessions is None:
            raise ValueError(
                f"agent {agent.name} takes its trajectory from traces but no session reader "
                "is configured"
            )
        budget = choose_poll_budget(agent.settings)
        doc, status, driven.trajectory_note = await poll_trajectory(
            deps.sessions,
            exp.agent,
            driven.harness_run_id,
            budget.seconds,
            wait_setting=budget.setting,
            origin=budget.origin,
            hint=HARNESS_HINT,
        )
        driven.trajectory_status = TrajectoryStatus(status)
        if doc is not None:
            driven.trajectory = validate_trajectory(doc)
    record = await build_agent_run(
        deps.blob_store,
        load_cost_map(deps.cfg.cost_map),
        agent.id,
        harness_run_id=driven.harness_run_id,
        status=driven.run_status,
        started_at=driven.started,
        ended_at=datetime.now(UTC),
        trajectory=driven.trajectory,
        trajectory_status=driven.trajectory_status,
        trajectory_note=driven.trajectory_note,
        answer=driven.answer,
        output=driven.output,
        error=driven.error,
        metrics=driven.metrics,
        wall_ms=driven.wall_ms,
        title=case_title(driven.case.input),
        model=exp.config.model or driven.reported_model,
        session_id=driven.session_id,
    )
    driven.metrics = record.metrics
    await deps.store.record_run(
        exp.id,
        driven.case.case_id,
        driven.repetition,
        record,
        invalid_reason=driven.invalid_reason,
        conversation=driven.conversation,
        holder=holder,
    )
    deps.progress(f"run {driven.case.case_id} #{driven.repetition} {driven.run_status}")
    if caps.provides.workspace and driven.metrics.get("artifacts"):
        await _persist_artifacts(deps, client, driven.harness_run_id, driven.metrics["artifacts"])
    if caps.provides.workspace and used is None:
        await _persist_workspace_tree(deps, client, driven.harness_run_id)
    if caps.accepts.cleanup and used is None:
        await _clean_up(client, driven.harness_run_id)
    return driven.reported_model


async def _used_id(
    deps: RunnerDeps, exp: Experiment, driven: DrivenRun, sessions: set[str]
) -> str | None:
    session_id = driven.session_id
    if session_id is not None and session_id in sessions:
        return (
            f"session id {session_id} was already used in experiment {exp.id}; "
            "each conversation needs its own session"
        )
    if session_id is not None:
        sessions.add(session_id)
    used = await deps.store.harness_run_id_used(exp.id, driven.harness_run_id)
    if used is None and session_id is not None:
        used = await deps.store.harness_run_id_used(exp.id, session_id)
    return used


@dataclass(frozen=True)
class DroppedCases:
    files: tuple[str, ...] = ()
    conversations: tuple[str, ...] = ()
    golden: tuple[str, ...] = ()

    def lines(self) -> list[str]:
        lines = []
        if self.files:
            lines.append(
                f"skipped {len(self.files)} case(s) with fixture files; the agent accepts "
                f"neither files nor file urls: {', '.join(self.files)}"
            )
        if self.conversations:
            lines.append(
                f"skipped {len(self.conversations)} conversation case(s); this agent cannot "
                "hold a conversation: it must declare provides.trajectory, and a harness must "
                "also declare accepts.conversation and serve its own trajectories: "
                f"{', '.join(self.conversations)}"
            )
        if self.golden:
            lines.append(
                f"skipped {len(self.golden)} golden conversation case(s); golden cases run "
                f"only in SDK runs: {', '.join(self.golden)}"
            )
        return lines


def _is_golden(case: CaseView) -> bool:
    return (
        case.conversation is not None
        and ConversationSpec.model_validate(case.conversation).user.mode == "golden"
    )


def runnable(
    cases: list[CaseView], caps: Capabilities, *, traced: bool
) -> tuple[list[CaseView], DroppedCases]:
    files = () if caps.accepts.file_input else tuple(sorted(c.case_id for c in cases if c.files))
    conversations: tuple[str, ...] = ()
    golden: tuple[str, ...] = ()
    if not supports_conversation(caps, traced=traced):
        conversations = tuple(sorted(c.case_id for c in cases if c.conversation is not None))
    elif caps.contract_version != SDK_CONTRACT_VERSION:
        golden = tuple(sorted(c.case_id for c in cases if _is_golden(c)))
    dropped = DroppedCases(files=files, conversations=conversations, golden=golden)
    skipped = {*files, *conversations, *golden}
    return [case for case in cases if case.case_id not in skipped], dropped


def check_inputs(agent: str, caps: Capabilities, cases: list[CaseView]) -> None:
    bad = {}
    for case in cases:
        errors = input_errors(caps.effective_input_schema, case.input)
        if errors:
            bad[case.case_id] = errors[0]
    if bad:
        code_driven = caps.contract_version == SDK_CONTRACT_VERSION
        raise InvalidCaseInputs(agent, bad, default_schema=code_driven and not caps.input_schema)


async def harness_capabilities(
    agent: AgentDefinition, api_key: str | None, transport: httpx2.AsyncBaseTransport | None
) -> Capabilities:
    client = HarnessClient(agent, api_key, transport=transport)
    try:
        return traced_capabilities(await client.capabilities(), agent)
    finally:
        await client.aclose()


async def prepare_experiment(
    factory: ExperimentFactory,
    req: ExperimentRequest,
    *,
    agent: AgentDefinition,
    caps: Capabilities,
    remote_evaluators: dict[str, RemoteEvaluator],
    judge: JudgeSettings | None,
    runner: str,
    holder: str,
    revision: GitRevision | None = None,
    extension_evaluators: Mapping[str, PythonEvaluator] = NO_EXTENSION_EVALUATORS,
    server_driven: bool = False,
) -> tuple[Experiment, DroppedCases]:
    model = req.model
    if model is not None and not caps.accepts.model_override:
        LOGGER.warning(
            "harness %s does not accept model override — running with its default model",
            req.agent,
        )
        model = None
    dataset = await factory.dataset(req.dataset)
    cases = await factory.cases_for(dataset.ref, req.selection, agent=agent.ref)
    cases, dropped = runnable(cases, caps, traced=agent.is_otel)
    if not cases:
        raise NothingRunnable(dataset.ref, dropped)
    check_inputs(req.agent, caps, cases)
    shadowed = set(remote_evaluators) | set(req.code_evaluators or [])
    if judge is None and (
        needs_judge(cases, extension_evaluators, shadowed) or judges_conversations(cases)
    ):
        raise NoJudge()
    if judge is not None and judge.provider is None:
        judging = [
            name
            for name in judging_extension_evaluators(cases, extension_evaluators)
            if name not in shadowed
        ]
        if judging:
            raise NeedsServerJudge(judging[0])
    if (
        judge is not None
        and judge.provider is not None
        and not server_driven
        and judges_conversations(cases)
    ):
        raise NeedsOwnConversationJudge()
    config = ExperimentConfig(
        model=model,
        judge=judge,
        simulator=req.simulator,
        selection=req.selection,
        revision=req.cases or revision,
        snapshot=ExperimentSnapshot(
            capabilities=caps.model_dump(),
            trajectory_source=agent.trajectory_source,
            trajectory_wait_seconds=agent.settings.trajectory_wait_seconds
            if req.trajectory_wait_seconds is None
            else req.trajectory_wait_seconds,
            remote_evaluators={
                name: evaluator.settings for name, evaluator in remote_evaluators.items()
            },
            code_evaluators=sorted(req.code_evaluators or []),
            evalkit_version=req.evalkit_version,
            evaluation_concurrency=req.evaluation_concurrency,
        ),
    )
    exp = await factory.create_experiment(
        NewExperiment(
            dataset=dataset.ref,
            agent=agent.ref,
            runner=runner,
            repetitions=req.repetitions,
            config=config,
            cases=[
                PinnedVersion(case_ref=case.case_ref, content_hash=case.content_hash)
                for case in cases
            ],
            holder=holder,
        )
    )
    return exp, dropped


async def _agent_for(deps: RunnerDeps, exp: Experiment) -> AgentDefinition:
    agent = await deps.agents.get(explicit(parse_slug(exp.agent)))
    if agent.archived:
        raise AgentArchived(agent.ref)
    return agent


def list_custom_evaluators(cases: Iterable[CaseView]) -> set[str]:
    return {name for case in cases for name in case.effective_evaluators.get("custom") or {}}


async def missing_local_keys(
    deps: RunnerDeps, agent: AgentDefinition, cases: Iterable[CaseView]
) -> list[str]:
    used = list_custom_evaluators(cases)
    lines = []
    if agent.harness_url is not None and deps.credentials.key_for("agent", agent.ref) is None:
        lines.append(
            f"no credentials.agents entry for {agent.ref} in evalkit.yaml; "
            "calling the harness without x-api-key"
        )
    for name, evaluator in (await deps.evaluators.in_workspace(agent.workspace)).items():
        if name in used and deps.credentials.key_for("evaluator", evaluator.ref) is None:
            lines.append(
                f"no credentials.evaluators entry for {evaluator.ref} in evalkit.yaml; "
                "calling it without x-api-key"
            )
    return lines


async def drive_experiment(deps: RunnerDeps, exp_id: int, holder: str | None = None) -> None:
    exp = await deps.store.get_experiment(exp_id)
    agent = await _agent_for(deps, exp)
    client = HarnessClient(
        agent,
        deps.credentials.key_for("agent", agent.ref, agent.harness_url),
        transport=deps.harness_transport,
    )
    # Runs execute under the experiment's snapshotted contract (capabilities,
    # model, pinned cases), never a fresh harness call, so resumed runs are
    # gated and modelled like the rest of the experiment.
    caps = Capabilities.model_validate(exp.config.snapshot.capabilities)
    model = exp.config.model
    try:
        cases = {case.case_id: case for case in await deps.store.pinned_cases(exp_id)}
        judge_key(deps, exp.config.judge, cases.values(), plays_user=True)
        simulator = resolve_simulator(deps, exp, cases.values())
        limit = agent.settings.max_concurrent_runs
        if caps.limits.max_concurrent_runs is not None:
            limit = min(limit, caps.limits.max_concurrent_runs)
        semaphore = asyncio.Semaphore(max(limit, 1))
        reported_models: list[str | None] = []
        sessions: set[str] = set()

        async def record(driven: DrivenRun) -> None:
            reported_models.append(
                await _record_one(deps, exp, client, caps, driven, holder, sessions)
            )

        async def bounded(case: CaseView, repetition: int) -> None:
            async with semaphore:
                driven = await _drive_one(
                    deps, exp, client, caps, case, repetition, model, simulator
                )
                if caps.accepts.cleanup:
                    await record(driven)
            if not caps.accepts.cleanup:
                await record(driven)

        await asyncio.gather(
            *(
                bounded(cases[pending.case_id], pending.repetition)
                for pending in await deps.store.pending_runs(exp_id)
            )
        )
        if model is None:
            observed = next((m for m in reported_models if m), None)
            if observed is not None:
                await deps.store.set_model(exp_id, observed)
    finally:
        await client.aclose()


async def _renew_forever(store: Store, exp_id: int, holder: str) -> None:
    renewed_at = time.monotonic()
    while True:
        await asyncio.sleep(RENEW_EVERY_SECONDS)
        try:
            renewed = await store.renew_lease(exp_id, holder)
        except Exception as exc:
            if time.monotonic() - renewed_at >= LEASE_SECONDS:
                raise LeaseLost(exp_id) from exc
            LOGGER.warning("renewing the lease on experiment %s failed: %s", exp_id, exc)
            continue
        if not renewed:
            LOGGER.warning("lost lease on experiment %s", exp_id)
            raise LeaseLost(exp_id)
        renewed_at = time.monotonic()


async def with_lease(store: Store, exp_id: int, holder: str, work: Awaitable[None]) -> None:
    renew = asyncio.create_task(_renew_forever(store, exp_id, holder))
    main = asyncio.ensure_future(work)
    try:
        await asyncio.wait({main, renew}, return_when=asyncio.FIRST_COMPLETED)
        if not main.done():
            main.cancel()
            await asyncio.gather(main, return_exceptions=True)
            renew.result()
        main.result()
    finally:
        renew.cancel()
        main.cancel()


async def run_leased(deps: RunnerDeps, exp_id: int, holder: str, work: Awaitable[None]) -> None:
    try:
        await with_lease(deps.store, exp_id, holder, work)
    except LeaseLost:
        raise
    except Exception as exc:
        await deps.store.transition(exp_id, ExperimentStatus.FAILED, holder, error=error_text(exc))
        raise
    await deps.store.transition(exp_id, ExperimentStatus.COMPLETED, holder)


async def run_experiment(deps: RunnerDeps, exp_id: int, holder: str) -> None:
    async def work() -> None:
        await drive_experiment(deps, exp_id, holder)
        await deps.store.transition(exp_id, ExperimentStatus.EVALUATING, holder)
        await evaluate_experiment(deps, exp_id, holder)

    await run_leased(deps, exp_id, holder, work())


async def rescore_experiment(
    deps: RunnerDeps, exp_id: int, holder: str, *, refetch_trajectories: bool = False
) -> None:
    await run_leased(
        deps,
        exp_id,
        holder,
        evaluate_experiment(deps, exp_id, holder, refetch_trajectories=refetch_trajectories),
    )


def judge_key_for(
    judge: JudgeSettings | None,
    api_key: str | None,
    cases: Iterable[CaseView],
    extension_evaluators: Mapping[str, PythonEvaluator] = NO_EXTENSION_EVALUATORS,
    *,
    plays_user: bool = False,
) -> str | None:
    cases = list(cases)
    if judge is None or judge.base_url is None:
        return None
    if not needs_judge(cases, extension_evaluators) and not (
        plays_user and judges_conversations(cases)
    ):
        return None
    if api_key is None:
        raise MissingJudgeKey(judge.base_url)
    return api_key


async def check_judge_key(
    store: Store, exp_id: int, api_key: str | None, *, plays_user: bool = False
) -> None:
    exp = await store.get_experiment(exp_id)
    judge_key_for(
        exp.config.judge, api_key, await store.pinned_cases(exp_id), plays_user=plays_user
    )


class JudgeChanged(ValueError):
    def __init__(self, exp_id: int):
        super().__init__(
            f"experiment {exp_id} was judged with another judge; re-scoring takes the same "
            "judge (its key may change). Re-judging with a different judge is not supported yet"
        )


def check_rescore_judge(exp: Experiment, judge: JudgeSettings | None) -> None:
    if judge is None:
        return
    if exp.config.judge is None or judge.model_dump() != exp.config.judge.model_dump():
        raise JudgeChanged(exp.id)


def judge_key(
    deps: RunnerDeps,
    judge: JudgeSettings | None,
    cases: Iterable[CaseView],
    *,
    plays_user: bool = False,
) -> str | None:
    return judge_key_for(
        judge, deps.judge_api_key, cases, deps.extension_evaluators, plays_user=plays_user
    )


def resolve_judge(
    deps: RunnerDeps, judge: JudgeSettings | None, cases: Iterable[CaseView]
) -> tuple[JudgeSettings | None, str | None]:
    cases = list(cases)
    if judge is None or judge.provider is None:
        return judge, judge_key(deps, judge, cases)
    if deps.server_evaluators is not None or not needs_judge(cases, deps.extension_evaluators):
        return judge, None
    base_url, api_key, api_type = deps.credentials.provider_judge(judge.provider)
    resolved = judge.model_copy(
        update={"provider": None, "base_url": base_url, "api_type": api_type}
    )
    return resolved, api_key


def resolve_simulator(
    deps: RunnerDeps, exp: Experiment, cases: Iterable[CaseView]
) -> SimulatorSetup | None:
    cases = list(cases)
    if not judges_conversations(cases):
        return None
    judge = exp.config.judge
    if judge is None:
        raise NoJudge()
    if judge.provider is None:
        api_key = judge_key(deps, judge, cases, plays_user=True)
        return SimulatorSetup(
            judge=judge,
            api_key=api_key,
            settings=exp.config.simulator,
            cost_map=load_cost_map(deps.cfg.cost_map),
        )
    base_url, api_key, api_type = deps.credentials.provider_judge(judge.provider)
    resolved = judge.model_copy(
        update={"provider": None, "base_url": base_url, "api_type": api_type}
    )
    return SimulatorSetup(
        judge=resolved,
        api_key=api_key,
        settings=exp.config.simulator,
        cost_map=load_cost_map(deps.cfg.cost_map),
    )


REFETCH_CONCURRENCY = 8


async def gather_bounded[T](
    limit: int, coros: list[Coroutine[Any, Any, T]], *, return_exceptions: bool = False
) -> list[Any]:
    slots = asyncio.Semaphore(limit)

    async def one(coro: Coroutine[Any, Any, T]) -> T:
        async with slots:
            return await coro

    return await asyncio.gather(*(one(c) for c in coros), return_exceptions=return_exceptions)


def _custom_scores(
    name: str, kind: Literal["evaluator", "gauge"], outcome: list[ScoreItem] | EvalError
) -> list[ScoreRow]:
    if isinstance(outcome, EvalError):
        return [ScoreRow(name=name, kind=kind, score=None, label="error", error=outcome.message)]
    return [
        ScoreRow(
            name=item.name,
            kind=kind,
            score=item.score,
            label=item.label,
            explanation=item.explanation,
        )
        for item in outcome
    ]


def _custom_rows(
    name: str,
    kind: Literal["evaluator", "gauge"],
    source: EvaluationSource,
    outcome: list[ScoreItem] | EvalError,
) -> list[EvaluationRow]:
    return evaluation_rows(name, source, _custom_scores(name, kind, outcome))


def custom_case_input(case: CaseView) -> dict:
    if not case.files:
        return dict(case.input)
    return {**case.input, "files": [file.model_dump() for file in case.files]}


async def score_builtin(
    deps: RunnerDeps,
    exp: Experiment,
    ctx: EvalContext,
    caps: Capabilities,
    run_id: int,
    name: str,
    config: dict,
) -> tuple[list[ScoreRow], ScoredOn]:
    evaluator = BUILTIN_EVALUATORS[name]
    server = (
        deps.server_evaluators
        if resolve_location(evaluator, exp.config.judge) is Location.SERVER
        else None
    )
    scored_on = ScoredOn.SERVER if server is not None else deps.scored_on
    try:
        if server is not None:
            result: ServerScore = await server.score(run_id, name, config)
            ctx.record_judge_usage(result.judge_usage)
            return result.rows, scored_on
        return await execute(evaluator, ctx, config, caps), scored_on
    except Exception as exc:
        error = error_text(exc)
        LOGGER.warning("evaluator %s errored on run %s: %s", name, run_id, error)
        return [ScoreRow(name=name, score=None, label="error", error=error)], scored_on


def custom_eval_case(case: CaseView, config: dict) -> EvalCase:
    return EvalCase(
        id=case.case_id, input=custom_case_input(case), expected=case.expected, config=config
    )


def trajectory_document(view: TrajectoryView | None) -> dict:
    return {} if view is None else view.trajectory.model_dump(exclude_none=True)


async def score_extension_evaluator(
    evaluator: PythonEvaluator,
    name: str,
    ctx: EvalContext,
    view: TrajectoryView | None,
    case: EvalCase,
) -> list[ScoreRow]:
    if evaluator.requires_trajectory and view is None:
        return [neutral_skip(name, "run has no trajectory")]
    outcome = await score_with_python_evaluator(
        evaluator,
        case=case,
        answer=ctx.answer,
        output=ctx.output,
        trajectory=trajectory_document(view),
        judge=EvaluatorJudge(ctx, name) if evaluator.uses_judge else None,
    )
    return _custom_scores(name, evaluator.kind, outcome)


async def score_extension_evaluator_on_server(
    server: ServerEvaluators,
    exp: Experiment,
    ctx: EvalContext,
    run_id: int,
    evaluator: ExtensionEvaluatorInfo,
    config: dict,
    local: ScoredOn,
) -> tuple[list[ScoreRow], ScoredOn]:
    name = evaluator.name
    judge = exp.config.judge
    if evaluator.uses_judge and (judge is None or judge.provider is None):
        error = NEEDS_SERVER_JUDGE.format(name=name)
        return [ScoreRow(name=name, score=None, label="error", error=error)], local
    try:
        result = await server.score(run_id, name, config)
    except Exception as exc:
        error = error_text(exc)
        LOGGER.warning("evaluator %s errored on run %s: %s", name, run_id, error)
        return [ScoreRow(name=name, score=None, label="error", error=error)], ScoredOn.SERVER
    ctx.record_judge_usage(result.judge_usage)
    return result.rows, ScoredOn.SERVER


async def _evaluate_run(
    deps: RunnerDeps,
    exp: Experiment,
    agent: AgentDefinition,
    caps: Capabilities,
    cost_map: dict,
    run: RunForScoring,
    judge: JudgeSettings | None,
    judge_api_key: str | None,
    configured_custom: dict[str, RemoteEvaluator],
    server_extensions: Mapping[str, ExtensionEvaluatorInfo],
    holder: str | None,
    *,
    force: bool = False,
) -> None:
    ctx, view = await build_context(
        deps.blob_store,
        agent,
        cost_map,
        run.agent_run,
        run.case,
        judge,
        judge_api_key,
        conversation=run.conversation,
        user_facing=UserFacingTools.declared(caps.provides),
    )
    answer = ctx.answer
    structured = ctx.output
    already = set() if force else run.done
    rows: list[EvaluationRow] = []
    evaluators = run.case.effective_evaluators

    for name, config in configured_builtins(evaluators).items():
        if set(BUILTIN_EVALUATORS[name].emits) <= already:
            continue
        scores, scored_on = await score_builtin(
            deps, exp, ctx, caps, run.experiment_run_id, name, config
        )
        rows.extend(evaluation_rows(name, EvaluationSource.BUILTIN, scores, scored_on))

    custom_config = evaluators.get("custom") or {}
    trajectory_doc = trajectory_document(view)
    for name, config in custom_config.items():
        if name in already:
            continue
        python_evaluator = deps.python_evaluators.get(name)
        if python_evaluator is not None:
            if python_evaluator.requires_trajectory and view is None:
                rows.extend(
                    evaluation_rows(
                        name, EvaluationSource.CODE, [neutral_skip(name, "run has no trajectory")]
                    )
                )
                continue
            outcome = await score_with_python_evaluator(
                python_evaluator,
                case=custom_eval_case(run.case, config),
                answer=answer,
                output=structured,
                trajectory=trajectory_doc,
            )
            rows.extend(_custom_rows(name, python_evaluator.kind, EvaluationSource.CODE, outcome))
            continue
        evaluator_cfg = configured_custom.get(name)
        extension_evaluator = deps.extension_evaluators.get(name)
        if evaluator_cfg is None and extension_evaluator is not None:
            scores = await score_extension_evaluator(
                extension_evaluator, name, ctx, view, custom_eval_case(run.case, config)
            )
            rows.extend(evaluation_rows(name, EvaluationSource.EXTENSION, scores))
            continue
        server_extension = server_extensions.get(name)
        if (
            evaluator_cfg is None
            and server_extension is not None
            and deps.server_evaluators is not None
        ):
            scores, scored_on = await score_extension_evaluator_on_server(
                deps.server_evaluators,
                exp,
                ctx,
                run.experiment_run_id,
                server_extension,
                config,
                deps.scored_on,
            )
            rows.extend(evaluation_rows(name, EvaluationSource.EXTENSION, scores, scored_on))
            continue
        if evaluator_cfg is None:
            rows.extend(
                evaluation_rows(
                    name,
                    EvaluationSource.REMOTE,
                    [
                        ScoreRow(
                            name=name,
                            score=None,
                            label="error",
                            error=f"custom evaluator {name} is not configured",
                        )
                    ],
                )
            )
            continue
        result = await score_with_custom_evaluator(
            evaluator_cfg,
            deps.credentials.key_for(
                "evaluator", evaluator_cfg.ref, evaluator_cfg.settings.endpoint
            ),
            case=custom_eval_case(run.case, config),
            answer=answer,
            output=structured,
            trajectory=trajectory_doc,
            transport=deps.custom_eval_transport,
        )
        rows.extend(_custom_rows(name, evaluator_cfg.wire_kind, EvaluationSource.REMOTE, result))

    rows.extend(await run_gauges(ctx, caps, already))

    if deps.scored_on is ScoredOn.SERVER:
        rows = [row.model_copy(update={"scored_on": ScoredOn.SERVER}) for row in rows]
    if rows:
        await deps.store.publish_evaluations(
            run.experiment_run_id, rows, force=force, holder=holder
        )
    deps.progress(f"scored {run.case.case_id} #{run.repetition} ({len(rows)} rows)")


async def _refetch(
    deps: RunnerDeps, exp: Experiment, agent: AgentDefinition, runs: list[RunForScoring]
) -> set[int]:
    if deps.sessions is None:
        raise ValueError("refetching trajectories needs a session reader")
    budget = (
        choose_poll_budget(agent.settings)
        if agent.settings.trace_source is not None
        else choose_poll_budget(agent.settings, exp.config.snapshot.trajectory_wait_seconds)
    )
    refetched: set[int] = set()
    sessions = deps.sessions

    async def one(run: RunForScoring) -> None:
        doc, status, note = await poll_trajectory(
            sessions,
            exp.agent,
            run.agent_run.harness_run_id,
            budget.seconds,
            wait_setting=budget.setting,
            origin=budget.origin,
            hint=HARNESS_HINT if agent.harness_url else TASK_HINT,
        )
        if doc is None:
            return
        trajectory = validate_trajectory(doc)
        if run.conversation is not None:
            stored, _ = await stored_trajectory_doc(deps.blob_store, agent.id, run.agent_run)
            marks = stored_marks(run.conversation, stored, run.agent_run)
            if marks is None:
                return
            trajectory = align_turns(trajectory, marks)
        trajectory.extra = {
            **(trajectory.extra or {}),
            "trajectory_status": status,
            "trajectory_note": note or "",
        }
        await store_trajectory(
            deps.blob_store,
            load_cost_map(deps.cfg.cost_map),
            agent.id,
            run.agent_run.harness_run_id,
            trajectory,
            TrajectoryStatus(status),
            exp.config.model,
        )
        refetched.add(run.experiment_run_id)
        deps.progress(f"refetched trajectory for {run.case.case_id} #{run.repetition}: {status}")

    await gather_bounded(
        REFETCH_CONCURRENCY,
        [one(run) for run in runs if run.agent_run.trajectory_status in REFETCHABLE],
    )
    return refetched


async def evaluate_experiment(
    deps: RunnerDeps,
    exp_id: int,
    holder: str | None = None,
    *,
    refetch_trajectories: bool = False,
) -> None:
    exp = await deps.store.get_experiment(exp_id)
    agent = await deps.agents.get(explicit(parse_slug(exp.agent)))
    caps = Capabilities.model_validate(exp.config.snapshot.capabilities)
    cost_map = load_cost_map(deps.cfg.cost_map)
    runs = await deps.store.runs_to_score(exp_id, force=False)
    refetched = await _refetch(deps, exp, agent, runs) if refetch_trajectories else set()
    judge, api_key = resolve_judge(deps, exp.config.judge, [run.case for run in runs])
    has_custom = any(run.case.effective_evaluators.get("custom") for run in runs)
    configured_custom = await deps.evaluators.in_workspace(agent.workspace) if has_custom else {}
    server_extensions = (
        await deps.server_evaluators.extension_evaluators()
        if has_custom and deps.server_evaluators is not None
        else {}
    )
    results = await gather_bounded(
        deps.evaluation_concurrency,
        [
            _evaluate_run(
                deps,
                exp,
                agent,
                caps,
                cost_map,
                run,
                judge,
                api_key,
                configured_custom,
                server_extensions,
                holder,
                force=run.experiment_run_id in refetched,
            )
            for run in runs
        ],
        return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, BaseException)]
    for error in errors:
        if not isinstance(error, Exception):
            raise error
    if errors:
        first = errors[0]
        raise ScoringFailed(exp_id, len(errors), len(results) - len(errors), first) from first
