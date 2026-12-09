from datetime import UTC, datetime
from typing import Annotated

from croniter import croniter
from fastapi import APIRouter, HTTPException
from pydantic import AfterValidator, AwareDatetime, BaseModel

from evalkit.api.access import ActorDep, StoresDep, writable, writable_endpoint
from evalkit.api.deps import ConfigDep, EndpointRuleDep
from evalkit.api.trace_checks import check_trace_source
from evalkit.contracts.enums import TrajectorySource
from evalkit.contracts.settings import AgentSettings
from evalkit.core.agents import AgentDefinition, driver
from evalkit.core.endpoints import check_project
from evalkit.core.workspace import Reference, slug

router = APIRouter(prefix="/api/agents", tags=["agents"])


def _http_url(value: str) -> str:
    if not value.lower().startswith(("http://", "https://")):
        raise ValueError("repo_url must start with http:// or https://")
    return value


HttpUrlStr = Annotated[str, AfterValidator(_http_url)]


def agent_view(agent: AgentDefinition) -> dict:
    return {
        "id": agent.id,
        "name": agent.name,
        "workspace": agent.workspace,
        "ref": agent.ref,
        "slug": slug(Reference(agent.name, agent.workspace)),
        "workspace_type": "shared" if agent.workspace_is_shared else "personal",
        "harness_url": agent.harness_url,
        "trajectory_source": agent.trajectory_source,
        "repo_url": agent.repo_url,
        "settings": agent.settings.model_dump(),
        "driver": driver(agent),
        "archived": agent.archived,
        "has_api_key": agent.has_api_key,
        "app_runs_stored_until": agent.app_runs_stored_until,
    }


@router.get("")
async def list_agents(
    stores: StoresDep, workspace: str | None = None, include_archived: bool = False
) -> list[dict]:
    return [
        agent_view(a)
        for a in await stores.agents.list_agents(
            workspace=workspace, include_archived=include_archived
        )
    ]


@router.get("/{ref}")
async def get_agent(ref: str, stores: StoresDep) -> dict:
    return agent_view(await stores.agents.get(ref))


def check_app_runs_cron(expression: str) -> None:
    if len(expression.split()) != 5 or not croniter.is_valid(expression):
        raise HTTPException(
            status_code=400,
            detail=f"app_runs_cron {expression!r} is not a cron expression of five fields, "
            "such as */5 * * * *",
        )


def check_app_runs_since(since: datetime | None) -> None:
    if since is not None and since > datetime.now(UTC):
        raise HTTPException(
            status_code=400,
            detail=f"app_runs_since {since.isoformat()} is in the future; "
            "give a time that has passed",
        )


class CreateAgent(BaseModel):
    workspace: str
    name: str
    harness_url: str | None = None
    trajectory_source: TrajectorySource = TrajectorySource.ATIF
    repo_url: HttpUrlStr | None = None
    settings: AgentSettings = AgentSettings()
    mapping: dict | None = None
    api_key: str | None = None
    app_runs_since: AwareDatetime | None = None


@router.post("")
async def create_agent(
    body: CreateAgent,
    stores: StoresDep,
    actor: ActorDep,
    rule: EndpointRuleDep,
    cfg: ConfigDep,
) -> dict:
    if body.settings.project is not None:
        check_project(body.settings.project)
    ws = await writable_endpoint(
        stores,
        actor,
        body.workspace,
        rule=rule,
        api_key="api_key" in body.model_fields_set,
        url=body.harness_url,
    )
    await check_trace_source(
        stores,
        body.settings,
        otel=body.trajectory_source == TrajectorySource.OTEL,
        rule=rule,
        page_traces=cfg.otel.import_page_traces,
    )
    check_app_runs_cron(body.settings.app_runs_cron)
    check_app_runs_since(body.app_runs_since)
    created = await stores.agents.create(
        ws,
        body.name,
        harness_url=body.harness_url,
        trajectory_source=body.trajectory_source,
        repo_url=body.repo_url,
        settings=body.settings,
        created_by=actor.id,
        mapping=body.mapping,
        api_key_encrypted=stores.keys.seal(body.api_key),
        app_runs_since=body.app_runs_since,
    )
    return agent_view(created)


class EditAgent(BaseModel):
    harness_url: str | None = None
    repo_url: HttpUrlStr | None = None
    settings: AgentSettings | None = None
    trajectory_source: TrajectorySource | None = None
    mapping: dict | None = None
    api_key: str | None = None
    app_runs_since: AwareDatetime | None = None


@router.patch("/{ref}")
async def edit_agent(
    ref: str,
    body: EditAgent,
    stores: StoresDep,
    actor: ActorDep,
    rule: EndpointRuleDep,
    cfg: ConfigDep,
) -> dict:
    if body.settings is not None and body.settings.project is not None:
        check_project(body.settings.project)
    current = await stores.agents.get(ref)
    url_changes = "harness_url" in body.model_fields_set and body.harness_url != current.harness_url
    await writable_endpoint(
        stores,
        actor,
        current.workspace,
        rule=rule,
        api_key="api_key" in body.model_fields_set,
        url=body.harness_url if url_changes else None,
    )
    source = body.trajectory_source or current.trajectory_source
    settings = body.settings or current.settings
    moved = (settings.trace_source, settings.project, settings.trace_filter) != (
        current.settings.trace_source,
        current.settings.project,
        current.settings.trace_filter,
    )
    if moved or source != current.trajectory_source:
        await check_trace_source(
            stores,
            settings,
            otel=source == TrajectorySource.OTEL,
            rule=rule,
            page_traces=cfg.otel.import_page_traces,
        )
    check_app_runs_cron(settings.app_runs_cron)
    check_app_runs_since(body.app_runs_since)
    clear = {k for k in ("harness_url", "repo_url", "api_key") if k in body.model_fields_set}
    edited = await stores.agents.edit(
        ref,
        harness_url=body.harness_url,
        repo_url=body.repo_url,
        settings=body.settings,
        clear=frozenset(clear),
        trajectory_source=body.trajectory_source,
        mapping=body.mapping,
        edited_by=actor.id,
        api_key_encrypted=stores.keys.seal(body.api_key),
        app_runs_since=body.app_runs_since,
    )
    return agent_view(edited)


@router.post("/{ref}/archive")
async def archive_agent(ref: str, stores: StoresDep, actor: ActorDep) -> dict:
    current = await stores.agents.get(ref)
    await writable(stores, actor, current.workspace)
    return agent_view(await stores.agents.archive(ref, archived_by=actor.id))


@router.post("/{ref}/restore")
async def restore_agent(ref: str, stores: StoresDep, actor: ActorDep) -> dict:
    current = await stores.agents.get(ref)
    await writable(stores, actor, current.workspace)
    return agent_view(await stores.agents.restore(ref))
