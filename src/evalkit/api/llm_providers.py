from collections.abc import Collection

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator

from evalkit.api.access import StoresDep
from evalkit.api.auth import AdminUser
from evalkit.api.deps import ConfigDep, EndpointRuleDep
from evalkit.contracts.settings import JudgeSettings, check_api_type
from evalkit.core.endpoints import (
    EndpointRule,
    check_llm_provider_endpoint,
    check_model_name,
    is_managed,
    parse_endpoint,
)
from evalkit.db.llm_providers import LlmProviderStore, LlmProviderView

router = APIRouter(tags=["llm providers"])

NO_DEFAULT_JUDGE = "no default judge; an admin sets one with evalkit judge-default set"
RESERVED_ADDRESS = "this address is reserved for the server's own provider"


def provider_view(row: LlmProviderView, trusted_llm: Collection[str]) -> dict:
    managed = is_managed(row.base_url, trusted_llm)
    view = row.model_dump(mode="json")
    return {**view, "base_url": None if managed else row.base_url, "managed": managed}


async def require_provider_judge(providers: LlmProviderStore, judge: JudgeSettings) -> str:
    registered = ", ".join(p.name for p in await providers.list_providers()) or "none"
    if judge.provider is None:
        raise HTTPException(
            status_code=400,
            detail=f"the server judges with a registered LLM provider, not a base_url "
            f"({judge.base_url}); pass a provider: {registered}",
        )
    if await providers.active_endpoint(judge.provider) is None:
        raise HTTPException(
            status_code=400,
            detail=f"{judge.provider} is not a registered LLM provider; registered: {registered}",
        )
    return judge.provider


async def check_new_base_url(base_url: str, rule: EndpointRule) -> None:
    parse_endpoint(base_url)
    if is_managed(base_url, rule.trusted_llm):
        raise HTTPException(status_code=403, detail=RESERVED_ADDRESS)
    await check_llm_provider_endpoint(base_url, rule=rule)


@router.get("/api/llm-providers")
async def list_llm_providers(
    stores: StoresDep, cfg: ConfigDep, include_archived: bool = False
) -> list[dict]:
    rows = await stores.providers.list_providers(include_archived=include_archived)
    return [provider_view(row, cfg.trusted_llm_endpoints) for row in rows]


@router.get("/api/llm-providers/{name}")
async def get_llm_provider(name: str, stores: StoresDep, cfg: ConfigDep) -> dict:
    return provider_view(await stores.providers.get(name), cfg.trusted_llm_endpoints)


class CreateLlmProvider(BaseModel):
    name: str
    base_url: str
    api_type: str = "openai"
    api_key: str | None = None

    @field_validator("api_type")
    @classmethod
    def _check_api_type(cls, api_type: str) -> str:
        return check_api_type(api_type)


@router.post("/api/llm-providers")
async def create_llm_provider(
    body: CreateLlmProvider,
    stores: StoresDep,
    rule: EndpointRuleDep,
    admin: AdminUser,
) -> dict:
    await check_new_base_url(body.base_url, rule)
    created = await stores.providers.create(
        body.name, body.base_url, stores.keys.seal(body.api_key), body.api_type
    )
    return provider_view(created, rule.trusted_llm)


class EditLlmProvider(BaseModel):
    base_url: str | None = None
    api_type: str | None = None
    api_key: str | None = None

    @field_validator("api_type")
    @classmethod
    def _check_api_type(cls, api_type: str | None) -> str | None:
        return api_type if api_type is None else check_api_type(api_type)


@router.patch("/api/llm-providers/{name}")
async def edit_llm_provider(
    name: str,
    body: EditLlmProvider,
    stores: StoresDep,
    rule: EndpointRuleDep,
    admin: AdminUser,
) -> dict:
    current = await stores.providers.get(name)
    changes = (
        body.base_url is not None or body.api_type is not None or "api_key" in body.model_fields_set
    )
    if changes and is_managed(current.base_url, rule.trusted_llm):
        raise HTTPException(
            status_code=403,
            detail=f"{name} is managed by the server; its address, API type and key "
            "can't be changed",
        )
    if body.base_url is not None and body.base_url != current.base_url:
        await check_new_base_url(body.base_url, rule)
    edited = await stores.providers.edit(
        name,
        base_url=body.base_url,
        api_type=body.api_type,
        api_key_encrypted=stores.keys.seal(body.api_key),
        clear_api_key="api_key" in body.model_fields_set and not body.api_key,
    )
    return provider_view(edited, rule.trusted_llm)


@router.post("/api/llm-providers/{name}/archive")
async def archive_llm_provider(
    name: str, stores: StoresDep, cfg: ConfigDep, admin: AdminUser
) -> dict:
    return provider_view(await stores.providers.archive(name), cfg.trusted_llm_endpoints)


@router.post("/api/llm-providers/{name}/restore")
async def restore_llm_provider(
    name: str, stores: StoresDep, cfg: ConfigDep, admin: AdminUser
) -> dict:
    return provider_view(await stores.providers.restore(name), cfg.trusted_llm_endpoints)


@router.get("/api/judge-default")
async def get_judge_default(stores: StoresDep) -> dict:
    judge = await stores.providers.default_judge()
    if judge is None:
        raise HTTPException(status_code=404, detail=NO_DEFAULT_JUDGE)
    return judge.model_dump(exclude_none=True)


@router.put("/api/judge-default")
async def set_judge_default(body: JudgeSettings, stores: StoresDep, admin: AdminUser) -> dict:
    check_model_name(body.model)
    return (await stores.providers.set_default_judge(body)).model_dump(exclude_none=True)
