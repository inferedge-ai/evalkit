import asyncio
import ipaddress
import socket
from collections.abc import Collection
from dataclasses import dataclass

import httpx2


class BlockedEndpoint(ValueError):
    pass


class UnsafeUrlPart(ValueError):
    pass


@dataclass(frozen=True)
class EndpointRule:
    allow_private: bool
    trusted: tuple[str, ...] = ()
    trusted_llm: tuple[str, ...] = ()


DEFAULT_PORTS = {"http": 80, "https": 443}
MAX_URL_PART = 200


def blocked(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not addr.is_global or addr.is_multicast or addr.is_reserved


def get_origin(url: httpx2.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


def parse_endpoint(url: str, *, owner: str | None = None) -> httpx2.URL:
    prefix = f"{owner}: " if owner else ""
    try:
        parsed = httpx2.URL(url)
    except httpx2.InvalidURL as exc:
        raise BlockedEndpoint(f"{prefix}{url} is not a valid URL: {exc}") from exc
    if parsed.scheme not in ("http", "https"):
        raise BlockedEndpoint(f"{prefix}{url} is not a URL that starts with http:// or https://")
    if not parsed.host:
        raise BlockedEndpoint(f"{prefix}{url} has no host; a URL looks like https://host/path")
    if parsed.port is not None and not 0 < parsed.port < 65536:
        raise BlockedEndpoint(f"{prefix}{url} has port {parsed.port}; a port is 1 to 65535")
    return parsed


async def check_endpoint(url: str, *, rule: EndpointRule, owner: str | None = None) -> None:
    parsed = parse_endpoint(url, owner=owner)
    if rule.allow_private:
        return
    if get_origin(parsed) in {get_origin(httpx2.URL(t)) for t in rule.trusted}:
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(parsed.host, None)
    except (socket.gaierror, UnicodeError) as exc:
        raise not_public(url, owner=owner) from exc
    if any(blocked(ipaddress.ip_address(info[4][0])) for info in infos):
        raise not_public(url, owner=owner)


def not_public(url: str, *, owner: str | None = None) -> BlockedEndpoint:
    prefix = f"{owner}: " if owner else ""
    return BlockedEndpoint(
        f"{prefix}{url} is not a public address; the operator can allow it with "
        "allow_private_endpoints: true or trusted_endpoints"
    )


def normalize_base_url(url: httpx2.URL) -> tuple[str, str, int, str, bytes, str, str]:
    port = url.port or DEFAULT_PORTS[url.scheme]
    return (
        url.scheme,
        url.host.lower(),
        port,
        url.path.rstrip("/"),
        url.query,
        url.userinfo.decode(),
        url.fragment,
    )


def is_managed(url: str, trusted_llm: Collection[str]) -> bool:
    if not trusted_llm:
        return False
    parsed = httpx2.URL(url)
    if parsed.scheme not in DEFAULT_PORTS or not parsed.host:
        return False
    target = normalize_base_url(parsed)
    return target in {normalize_base_url(httpx2.URL(t)) for t in trusted_llm}


async def check_llm_provider_endpoint(
    url: str, *, rule: EndpointRule, owner: str | None = None
) -> None:
    if is_managed(url, rule.trusted_llm):
        return
    await check_endpoint(url, rule=rule, owner=owner)


def check_model_name(model: str) -> None:
    if not 0 < len(model) <= MAX_URL_PART:
        raise UnsafeUrlPart(f"a judge model name is 1 to {MAX_URL_PART} characters")
    if any(c.isspace() or not c.isprintable() or c in "?#%\\" for c in model):
        raise UnsafeUrlPart(
            f"judge model {model!r} has a space, a control character or one of ? # % \\"
        )
    if any(part in ("", ".", "..") for part in model.split("/")):
        raise UnsafeUrlPart(f"judge model {model!r} has an empty, . or .. part between slashes")


def check_project(project: str) -> None:
    if not 0 < len(project) <= MAX_URL_PART:
        raise UnsafeUrlPart(f"a trace project name is 1 to {MAX_URL_PART} characters")
    if project in (".", ".."):
        raise UnsafeUrlPart(f"trace project {project!r} is not a project name")
    if any(not c.isprintable() or c in "/\\?#%" for c in project):
        raise UnsafeUrlPart(
            f"trace project {project!r} has a control character or one of / \\ ? # %"
        )


def check_judge_base_url(url: str, rule: EndpointRule) -> None:
    if rule.allow_private or is_managed(url, rule.trusted_llm):
        return
    parsed = parse_endpoint(url)
    if any(same_origin(parsed, httpx2.URL(t)) for t in rule.trusted):
        return
    if any(same_origin(parsed, httpx2.URL(t)) for t in rule.trusted_llm):
        raise not_public(url)


def same_origin(a: httpx2.URL, b: httpx2.URL) -> bool:
    return normalize_base_url(a)[:3] == normalize_base_url(b)[:3]
