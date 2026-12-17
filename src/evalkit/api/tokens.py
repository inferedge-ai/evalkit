from fastapi import APIRouter, HTTPException

from evalkit.api.access import StoresDep
from evalkit.api.auth import CurrentUser

router = APIRouter(prefix="/api/tokens", tags=["tokens"])


@router.post("")
async def create_token() -> dict:
    raise HTTPException(
        status_code=410,
        detail="agent tokens are no longer minted; mint a tracing token for the agent's "
        "workspace with evalkit tokens create --workspace <workspace> --name <name>",
    )


@router.get("")
async def list_tokens(stores: StoresDep, user: CurrentUser) -> list[dict]:
    rows = await stores.tokens.list(user_id=None if user.is_admin else user.id)
    return [r.model_dump(mode="json") for r in rows]


@router.delete("/{token_id}")
async def revoke_token(token_id: int, stores: StoresDep, user: CurrentUser) -> dict:
    if not await stores.tokens.revoke(
        token_id, user_id=None if user.is_admin else user.id, revoked_by=user.id
    ):
        raise HTTPException(status_code=404, detail="unknown token")
    return {"ok": True}
