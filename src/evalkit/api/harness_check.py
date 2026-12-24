import asyncio

from fastapi import APIRouter, HTTPException

from evalkit.api.access import ActorDep, StoresDep, require, workspace_ref
from evalkit.api.deps import EndpointRuleDep
from evalkit.api.server_keys import server_keys
from evalkit.core.access import can_use_agent
from evalkit.core.agents import explicit, server_may_drive
from evalkit.core.harness_check import check_harness
from evalkit.core.workspace import parse_slug

router = APIRouter(prefix="/api/agents", tags=["agents"])
CHECK_TIMEOUT_SECONDS = 120


@router.post("/{agent}/check")
async def run_check(
    agent: str,
    stores: StoresDep,
    rule: EndpointRuleDep,
    actor: ActorDep,
) -> dict:
    definition = await stores.agents.get(explicit(parse_slug(agent)))
    ws = await workspace_ref(stores, definition.workspace)
    require(can_use_agent(actor, ws), f"only the owner of @{ws.name} can check {definition.ref}")
    if definition.archived:
        raise HTTPException(status_code=409, detail=f"agent {definition.ref} is archived")
    if definition.harness_url is None:
        raise HTTPException(status_code=400, detail=f"{definition.ref} has no harness_url")
    if not server_may_drive(definition):
        raise HTTPException(
            status_code=400,
            detail=f"the server does not drive {definition.ref}; its owner checks it with "
            f"evalkit harness check {definition.ref}",
        )
    keys, _ = await server_keys(stores, definition, None, rule=rule)
    try:
        report = await asyncio.wait_for(
            check_harness(
                definition,
                keys.key_for("agent", definition.ref),
                stores.deps.blob_store,
                transport=stores.deps.harness_transport,
                sessions=stores.deps.sessions,
            ),
            timeout=CHECK_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail=f"the check of {definition.ref} took longer than {CHECK_TIMEOUT_SECONDS}s; "
            f"run evalkit harness check {definition.ref} to check it without a limit",
        ) from exc
    return {"agent": agent, "checks": report}
