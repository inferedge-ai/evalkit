import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import State

from evalkit.api.auth import CurrentUser
from evalkit.config import Config
from evalkit.core.endpoints import EndpointRule
from evalkit.db.session import tenant_session


def get_config(request: Request) -> Config:
    return request.app.state.cfg


def get_holder(request: Request) -> str:
    return request.app.state.holder


async def get_session(request: Request, user: CurrentUser) -> AsyncIterator[AsyncSession]:
    async with tenant_session(request.app.state.session_factory, user.tenant_id) as session:
        yield session


ConfigDep = Annotated[Config, Depends(get_config)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
HolderDep = Annotated[str, Depends(get_holder)]


PrivateEndpointResolver = Callable[[str], bool | Awaitable[bool]]


async def resolve_tenant_allow_private_endpoints(
    resolve: PrivateEndpointResolver | None, cfg: Config, tenant_id: str
) -> bool:
    if resolve is None:
        return cfg.allow_private_endpoints
    allowed = resolve(tenant_id)
    if inspect.isawaitable(allowed):
        return await allowed
    return allowed


async def get_allow_private_endpoints(request: Request, cfg: ConfigDep, user: CurrentUser) -> bool:
    return await resolve_tenant_allow_private_endpoints(
        request.app.state.resolve_allow_private_endpoints, cfg, user.tenant_id
    )


AllowPrivateEndpointsDep = Annotated[bool, Depends(get_allow_private_endpoints)]


def get_endpoint_rule(cfg: ConfigDep, allow_private: AllowPrivateEndpointsDep) -> EndpointRule:
    return EndpointRule(
        allow_private, tuple(cfg.trusted_endpoints), tuple(cfg.trusted_llm_endpoints)
    )


EndpointRuleDep = Annotated[EndpointRule, Depends(get_endpoint_rule)]


async def build_tenant_endpoint_rule(state: State, tenant_id: str) -> EndpointRule:
    allow_private = await resolve_tenant_allow_private_endpoints(
        state.resolve_allow_private_endpoints, state.cfg, tenant_id
    )
    return EndpointRule(
        allow_private,
        tuple(state.cfg.trusted_endpoints),
        tuple(state.cfg.trusted_llm_endpoints),
    )
