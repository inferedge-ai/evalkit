import asyncio
import ipaddress
import socket
from collections.abc import Iterable

import httpcore
import httpcore2
import httpx
import httpx2

from evalkit.core.endpoints import (
    DEFAULT_PORTS,
    EndpointRule,
    blocked,
    is_managed,
    not_public,
)

DEFAULT_LIMITS = httpx2.Limits(max_connections=100, max_keepalive_connections=20)
FALLBACK_CONNECT_SECONDS = 5.0


def connect_origins(urls: Iterable[str]) -> frozenset[tuple[str, int]]:
    parsed = [httpx2.URL(url) for url in urls]
    return frozenset((u.host.lower(), u.port or DEFAULT_PORTS[u.scheme]) for u in parsed)


async def resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def checked_addresses(
    host: str, port: int, *, rule: EndpointRule, trusted: frozenset[tuple[str, int]]
) -> list[str]:
    if rule.allow_private or (host.lower(), port) in trusted:
        return [host]
    try:
        addresses = await resolve(host, port)
    except (socket.gaierror, UnicodeError) as exc:
        raise not_public(f"{host}:{port}") from exc
    if any(blocked(ipaddress.ip_address(address)) for address in addresses):
        raise not_public(f"{host}:{port}")
    return list(dict.fromkeys(addresses))


def fallback_timeout(timeout: float | None) -> float:
    return FALLBACK_CONNECT_SECONDS if timeout is None else min(timeout, FALLBACK_CONNECT_SECONDS)


class GuardedBackend(httpcore2.AsyncNetworkBackend):
    def __init__(
        self,
        rule: EndpointRule,
        trusted: frozenset[tuple[str, int]],
        inner: httpcore2.AsyncNetworkBackend | None = None,
    ) -> None:
        self.rule = rule
        self.trusted = trusted
        self.inner = inner or httpcore2.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        addresses = await checked_addresses(host, port, rule=self.rule, trusted=self.trusted)
        for address in addresses[:-1]:
            try:
                return await self.inner.connect_tcp(
                    address,
                    port,
                    timeout=fallback_timeout(timeout),
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout):
                continue
        return await self.inner.connect_tcp(
            addresses[-1],
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class GuardedHttpcoreBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        rule: EndpointRule,
        trusted: frozenset[tuple[str, int]],
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self.rule = rule
        self.trusted = trusted
        self.inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await checked_addresses(host, port, rule=self.rule, trusted=self.trusted)
        for address in addresses[:-1]:
            try:
                return await self.inner.connect_tcp(
                    address,
                    port,
                    timeout=fallback_timeout(timeout),
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                continue
        return await self.inner.connect_tcp(
            addresses[-1],
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


def judge_trusted(rule: EndpointRule, base_url: str) -> tuple[str, ...]:
    if is_managed(base_url, rule.trusted_llm):
        return (*rule.trusted, *rule.trusted_llm)
    return rule.trusted


class GuardedTransport(httpx2.AsyncHTTPTransport):
    def __init__(
        self,
        rule: EndpointRule,
        *,
        trusted: Iterable[str] | None = None,
        limits: httpx2.Limits = DEFAULT_LIMITS,
        backend: httpcore2.AsyncNetworkBackend | None = None,
    ) -> None:
        origins = connect_origins(rule.trusted if trusted is None else trusted)
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=httpx2.create_ssl_context(),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=GuardedBackend(rule, origins, backend),
        )


class GuardedHttpxTransport(httpx.AsyncHTTPTransport):
    def __init__(
        self,
        rule: EndpointRule,
        *,
        trusted: Iterable[str],
        backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=DEFAULT_LIMITS.max_connections,
            max_keepalive_connections=DEFAULT_LIMITS.max_keepalive_connections,
            keepalive_expiry=DEFAULT_LIMITS.keepalive_expiry,
            network_backend=GuardedHttpcoreBackend(rule, connect_origins(trusted), backend),
        )
