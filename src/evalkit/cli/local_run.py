from __future__ import annotations

import os
from collections.abc import Callable

import httpx2

from evalkit import version
from evalkit.client import oidc
from evalkit.client.agents import HttpAgents
from evalkit.client.api import AsyncApi
from evalkit.client.blob import HttpBlobStore
from evalkit.client.connection import Connection
from evalkit.client.evaluators import HttpEvaluators
from evalkit.client.server_evaluators import HttpServerEvaluators
from evalkit.client.sessions import build_session_reader
from evalkit.client.store import HttpStore, local_holder
from evalkit.config import LocalConfig
from evalkit.contracts.enums import ExperimentStatus
from evalkit.contracts.settings import JudgeSettings, SimulatorSettings
from evalkit.core.agents import AgentDefinition, explicit
from evalkit.core.harness_check import check_harness
from evalkit.core.runner import (
    EVALUATION_CONCURRENCY,
    ExperimentRequest,
    RunnerDeps,
    check_judge_key,
    harness_capabilities,
    missing_local_keys,
    rescore_experiment,
    run_experiment,
)
from evalkit.core.workspace import Reference, slug
from evalkit.credentials import CredentialRegistry
from evalkit.store.base import GitRevision, Selection


def credentials(local: LocalConfig, conn: Connection) -> CredentialRegistry:
    return CredentialRegistry(local.credentials, os.environ, home=conn.username)


def holder_for(conn: Connection) -> str:
    return local_holder(conn.username or "unknown")


def _deps(
    local: LocalConfig,
    conn: Connection,
    api: AsyncApi,
    exp_id: int,
    definition: AgentDefinition,
    progress: Callable[[str], None],
    harness_transport: httpx2.AsyncBaseTransport | None,
    custom_eval_transport: httpx2.AsyncBaseTransport | None,
    evaluation_concurrency: int,
    judge_api_key: str | None,
) -> RunnerDeps:
    return RunnerDeps(
        cfg=local,
        store=HttpStore(api),
        blob_store=HttpBlobStore(api, exp_id),
        agents=HttpAgents(api),
        evaluators=HttpEvaluators(api),
        credentials=credentials(local, conn),
        harness_transport=harness_transport,
        custom_eval_transport=custom_eval_transport,
        progress=progress,
        sessions=build_session_reader(api, definition),
        evaluation_concurrency=evaluation_concurrency,
        server_evaluators=HttpServerEvaluators(api),
        judge_api_key=judge_api_key,
    )


async def run_local(
    conn: Connection,
    local: LocalConfig,
    *,
    agent: Reference,
    dataset_slug: str,
    selection: Selection,
    repetitions: int,
    model: str | None,
    resume: int | None,
    revision: GitRevision,
    progress: Callable[[str], None],
    judge: JudgeSettings | None = None,
    judge_api_key: str | None = None,
    simulator: SimulatorSettings | None = None,
    evaluation_concurrency: int = EVALUATION_CONCURRENCY,
    transport: httpx2.AsyncBaseTransport | None = None,
    custom_eval_transport: httpx2.AsyncBaseTransport | None = None,
    api_transport: httpx2.AsyncBaseTransport | None = None,
) -> int:
    api = AsyncApi(conn.url, oidc.build_auth(conn), transport=api_transport)
    holder = holder_for(conn)
    try:
        await api.require_same_version()
        store = HttpStore(api)
        definition = await HttpAgents(api).get(explicit(agent))
        if resume is None:
            caps = await harness_capabilities(
                definition, credentials(local, conn).key_for("agent", definition.ref), transport
            )
            exp, dropped = await store.start_experiment(
                ExperimentRequest(
                    dataset=dataset_slug,
                    agent=slug(agent),
                    selection=selection,
                    repetitions=repetitions,
                    model=model,
                    capabilities=caps,
                    cases=revision,
                    evalkit_version=version.current(),
                    judge=judge,
                    simulator=simulator,
                    holder=holder,
                )
            )
            for line in dropped.lines():
                progress(line)
        else:
            await check_judge_key(store, resume, judge_api_key, plays_user=True)
            exp = await store.transition(resume, ExperimentStatus.RUNNING, holder)
        progress(f"experiment {exp.id} (#{exp.number} of {exp.dataset})")
        deps = _deps(
            local,
            conn,
            api,
            exp.id,
            definition,
            progress,
            transport,
            custom_eval_transport,
            evaluation_concurrency,
            judge_api_key,
        )
        for line in await missing_local_keys(
            deps, await deps.agents.get(explicit(agent)), await store.pinned_cases(exp.id)
        ):
            progress(line)
        await run_experiment(deps, exp.id, holder)
        return exp.id
    finally:
        await api.aclose()


async def evaluate_local(
    conn: Connection,
    local: LocalConfig,
    exp_id: int,
    *,
    progress: Callable[[str], None],
    custom_eval_transport: httpx2.AsyncBaseTransport | None = None,
    api_transport: httpx2.AsyncBaseTransport | None = None,
    refetch_trajectories: bool = False,
    evaluation_concurrency: int = EVALUATION_CONCURRENCY,
    judge_api_key: str | None = None,
) -> None:
    api = AsyncApi(conn.url, oidc.build_auth(conn), transport=api_transport)
    holder = holder_for(conn)
    try:
        await api.require_same_version()
        exp = await HttpStore(api).get_experiment(exp_id)
        deps = _deps(
            local,
            conn,
            api,
            exp_id,
            await HttpAgents(api).get(exp.agent),
            progress,
            None,
            custom_eval_transport,
            evaluation_concurrency,
            judge_api_key,
        )
        await check_judge_key(deps.store, exp_id, judge_api_key)
        await deps.store.transition(exp_id, ExperimentStatus.EVALUATING, holder)
        await rescore_experiment(deps, exp_id, holder, refetch_trajectories=refetch_trajectories)
    finally:
        await api.aclose()


async def mark_interrupted(conn: Connection, exp_id: int, user: str) -> None:
    api = AsyncApi(conn.url, oidc.build_auth(conn))
    try:
        await HttpStore(api).transition(
            exp_id,
            ExperimentStatus.FAILED,
            holder_for(conn),
            error=f"interrupted: cancelled by {user}",
        )
    finally:
        await api.aclose()


async def local_input_schema(
    conn: Connection,
    local: LocalConfig,
    agent: Reference,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    api_transport: httpx2.AsyncBaseTransport | None = None,
) -> dict:
    api = AsyncApi(conn.url, oidc.build_auth(conn), transport=api_transport)
    try:
        definition = await HttpAgents(api).get(explicit(agent))
    finally:
        await api.aclose()
    key = credentials(local, conn).key_for("agent", definition.ref)
    caps = await harness_capabilities(definition, key, transport)
    return caps.effective_input_schema


async def check_local(
    conn: Connection,
    local: LocalConfig,
    agent: Reference,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    api_transport: httpx2.AsyncBaseTransport | None = None,
) -> dict[str, dict]:
    api = AsyncApi(conn.url, oidc.build_auth(conn), transport=api_transport)
    try:
        blob_store = HttpBlobStore(api, None)
        definition = await HttpAgents(api).get(explicit(agent))
        return await check_harness(
            definition,
            credentials(local, conn).key_for("agent", definition.ref),
            blob_store,
            transport=transport,
            sessions=build_session_reader(api, definition),
            agent_slug=slug(agent),
        )
    finally:
        await api.aclose()
