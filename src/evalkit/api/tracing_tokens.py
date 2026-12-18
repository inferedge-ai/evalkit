from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from evalkit.api.access import ActorDep, StoresDep, require, workspace_ref, writable
from evalkit.core.access import can_write
from evalkit.db.tokens import DuplicateTokenName

router = APIRouter(prefix="/api/workspaces", tags=["tracing-tokens"])


class CreateTracingToken(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=1000)


@router.post("/{ws}/tracing-tokens")
async def create_tracing_token(
    ws: str, body: CreateTracingToken, stores: StoresDep, actor: ActorDep
) -> dict:
    ref = await writable(stores, actor, ws)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name must not be blank")
    description = (body.description or "").strip() or None
    try:
        token, record = await stores.tracing_tokens.create(
            workspace_id=ref.id,
            workspace=ref.name,
            name=name,
            description=description,
            user_id=actor.id,
        )
    except DuplicateTokenName as exc:
        raise HTTPException(
            status_code=409, detail=f"@{ws} already has a tracing token named {name!r}"
        ) from exc
    return {**record.model_dump(mode="json"), "token": token}


@router.get("/{ws}/tracing-tokens")
async def list_tracing_tokens(ws: str, stores: StoresDep) -> list[dict]:
    ref = await workspace_ref(stores, ws)
    rows = await stores.tracing_tokens.list(workspace_id=ref.id)
    return [row.model_dump(mode="json") for row in rows]


@router.delete("/{ws}/tracing-tokens/{token_id}")
async def revoke_tracing_token(ws: str, token_id: int, stores: StoresDep, actor: ActorDep) -> dict:
    ref = await workspace_ref(stores, ws)
    require(can_write(actor, ref), f"you cannot revoke tracing tokens of @{ws}")
    if not await stores.tracing_tokens.revoke(token_id, workspace_id=ref.id, revoked_by=actor.id):
        raise HTTPException(status_code=404, detail=f"unknown tracing token {token_id} in @{ws}")
    return {"ok": True}
