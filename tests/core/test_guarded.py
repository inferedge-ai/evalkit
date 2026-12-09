import asyncio
import socket
from collections.abc import Iterator

import httpcore
import httpcore2
import httpx2
import pytest
from pydantic import BaseModel

from evalkit.contracts.custom_evaluator import EvalCase
from evalkit.contracts.enums import EvaluatorKind, TraceProvider
from evalkit.contracts.notes import API_TYPES
from evalkit.contracts.settings import JudgeSettings, RemoteEvaluatorSettings
from evalkit.core import guarded
from evalkit.core.custom_eval import EvalError, score_with_custom_evaluator
from evalkit.core.endpoints import BlockedEndpoint, EndpointRule, check_endpoint
from evalkit.core.guarded import GuardedBackend, GuardedHttpcoreBackend, GuardedTransport
from evalkit.core.harness import HarnessClient
from evalkit.core.judge import JudgeFailed, call_judge
from evalkit.core.remote_evaluators import RemoteEvaluator
from evalkit.core.traces.sources import client_for
from tests.fake_agents import fake_agent

REFUSE = EndpointRule(allow_private=False)
PUBLIC = "93.184.216.34"
PRIVATE = "10.0.0.5"
REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: text/plain\r\n\r\nok"


def addrinfo(address: str, port: int) -> list:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]


@pytest.fixture
def dns(monkeypatch) -> Iterator[dict[str, list[str]]]:
    answers: dict[str, list[str]] = {}

    def lookup(host, port, *args, **kwargs):
        host = host.decode() if isinstance(host, bytes) else host
        if host not in answers:
            raise socket.gaierror(socket.EAI_NONAME, "unknown host")
        address = answers[host].pop(0) if len(answers[host]) > 1 else answers[host][0]
        return addrinfo(address, int(port or 0))

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    yield answers


class Stream(httpcore2.AsyncNetworkStream):
    def __init__(self, log: list) -> None:
        self.log = log
        self.reply = REPLY

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        reply, self.reply = self.reply, b""
        return reply

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.log.append(("write", buffer))

    async def aclose(self) -> None:
        return None

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.log.append(("start_tls", server_hostname))
        return self


class Recorder(httpcore2.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.log: list = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.log.append(("connect", host, port))
        return Stream(self.log)

    async def sleep(self, seconds: float) -> None:
        return None


async def fetch(url: str, rule: EndpointRule, backend: Recorder) -> httpx2.Response:
    async with httpx2.AsyncClient(transport=GuardedTransport(rule, backend=backend)) as client:
        return await client.get(url)


async def test_a_host_that_turns_private_after_the_check_is_refused_at_connect(dns):
    dns["rebind.test"] = [PUBLIC, PRIVATE]
    await check_endpoint("http://rebind.test/v1", rule=REFUSE)
    backend = Recorder()
    with pytest.raises(BlockedEndpoint, match="is not a public address"):
        await fetch("http://rebind.test/v1", REFUSE, backend)
    assert backend.log == []


@pytest.mark.parametrize("answer", [[PRIVATE], ["127.0.0.1"], ["169.254.169.254"], None])
async def test_a_private_or_unknown_host_is_refused_without_naming_its_address(dns, answer):
    if answer is not None:
        dns["internal.test"] = answer
    backend = Recorder()
    with pytest.raises(BlockedEndpoint) as refused:
        await fetch("http://internal.test:8080/x", REFUSE, backend)
    assert str(refused.value) == (
        "internal.test:8080 is not a public address; the operator can allow it with "
        "allow_private_endpoints: true or trusted_endpoints"
    )
    assert backend.log == []


async def test_the_connection_goes_to_the_checked_address(dns):
    dns["public.test"] = [PUBLIC, PRIVATE]
    backend = Recorder()
    response = await fetch("http://public.test/x", REFUSE, backend)
    assert response.text == "ok"
    assert backend.log[0] == ("connect", PUBLIC, 80)
    assert b"Host: public.test" in backend.log[1][1]


SECOND = "93.184.216.35"


class DownAt(Recorder):
    def __init__(self, down: set[str]) -> None:
        super().__init__()
        self.down = down

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.log.append(("connect", host, port))
        if host in self.down:
            raise httpcore2.ConnectError(f"{host} is down")
        return Stream(self.log)


@pytest.fixture
def two_addresses(monkeypatch) -> None:
    def lookup(host, port, *args, **kwargs):
        return [*addrinfo(PUBLIC, int(port or 0)), *addrinfo(SECOND, int(port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


async def test_a_down_address_falls_back_to_the_next_checked_one(two_addresses):
    backend = DownAt({PUBLIC})
    response = await fetch("http://public.test/x", REFUSE, backend)
    assert response.text == "ok"
    assert backend.log[:2] == [("connect", PUBLIC, 80), ("connect", SECOND, 80)]


async def test_every_address_down_raises_the_last_error(two_addresses):
    backend = DownAt({PUBLIC, SECOND})
    with pytest.raises(httpx2.ConnectError, match=f"{SECOND} is down"):
        await fetch("http://public.test/x", REFUSE, backend)
    assert [entry[1] for entry in backend.log] == [PUBLIC, SECOND]


async def test_https_checks_the_certificate_against_the_host_name(dns):
    dns["public.test"] = [PUBLIC]
    backend = Recorder()
    await fetch("https://public.test/x", REFUSE, backend)
    assert backend.log[:2] == [("connect", PUBLIC, 443), ("start_tls", "public.test")]


async def test_tls_from_the_pool_verifies_the_host_name():
    transport = GuardedTransport(REFUSE)
    context = transport._pool._ssl_context
    assert context.check_hostname and context.verify_mode.name == "CERT_REQUIRED"


async def test_a_trusted_origin_connects_by_name_without_a_lookup(dns):
    rule = EndpointRule(False, ("http://gateway.internal:4000/v1",))
    backend = Recorder()
    await fetch("http://GATEWAY.internal:4000/any/path", rule, backend)
    assert backend.log[0] == ("connect", "gateway.internal", 4000)


async def test_a_trusted_origin_does_not_trust_other_ports(dns):
    dns["gateway.internal"] = [PRIVATE]
    rule = EndpointRule(False, ("http://gateway.internal:4000",))
    with pytest.raises(BlockedEndpoint):
        await fetch("http://gateway.internal:4001/", rule, Recorder())


async def test_a_managed_llm_origin_is_not_trusted_for_other_clients(dns):
    dns["gateway.internal"] = [PRIVATE]
    rule = EndpointRule(False, (), ("http://gateway.internal:4000/v1",))
    with pytest.raises(BlockedEndpoint):
        await fetch("http://gateway.internal:4000/v1", rule, Recorder())


async def test_a_tenant_allowed_private_addresses_connects_as_is(dns):
    backend = Recorder()
    await fetch("http://internal.test/x", EndpointRule(allow_private=True), backend)
    assert backend.log[0] == ("connect", "internal.test", 80)


async def test_the_backend_checks_every_new_connection(dns):
    dns["flip.test"] = [PUBLIC, PRIVATE]
    inner = Recorder()
    backend = GuardedBackend(REFUSE, frozenset(), inner)
    await backend.connect_tcp("flip.test", 443)
    with pytest.raises(BlockedEndpoint):
        await backend.connect_tcp("flip.test", 443)
    assert inner.log == [("connect", PUBLIC, 443)]


async def test_env_proxies_do_not_reach_a_guarded_client(dns, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.test:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.test:3128")
    dns["public.test"] = [PUBLIC]
    backend = Recorder()
    await fetch("http://public.test/x", REFUSE, backend)
    assert backend.log[0] == ("connect", PUBLIC, 80)


async def test_the_harness_client_takes_the_guard(dns):
    dns["harness.test"] = [PRIVATE]
    client = HarnessClient(fake_agent(harness_url="http://harness.test"), None, rule=REFUSE)
    with pytest.raises(BlockedEndpoint):
        await client.capabilities()
    await client.aclose()


async def test_trace_source_clients_take_the_guard(dns):
    dns["phoenix.test"] = [PRIVATE]
    source = client_for(TraceProvider.PHOENIX, "http://phoenix.test", None, 25, rule=REFUSE)
    with pytest.raises(BlockedEndpoint):
        await source.check_project("p")


async def test_remote_evaluators_take_the_guard(dns):
    dns["evaluator.test"] = [PRIVATE]
    evaluator = RemoteEvaluator(
        name="e",
        workspace="dev",
        kind=EvaluatorKind.SCORE,
        settings=RemoteEvaluatorSettings(endpoint="http://evaluator.test/e", timeout_seconds=1),
    )
    result = await score_with_custom_evaluator(
        evaluator,
        None,
        case=EvalCase(id="c", input={}, config={}),
        answer="a",
        trajectory={},
        rule=REFUSE,
    )
    assert isinstance(result, EvalError) and "is not a public address" in result.message


class Verdict(BaseModel):
    score: float


async def judge(base_url: str, rule: EndpointRule, api_type: str = "openai") -> Verdict:
    cfg = JudgeSettings(
        base_url=base_url,
        model="judge-model",
        api_type=api_type,
        params={"api_version": "2024-10-21"} if api_type == "azure" else {},
    )
    verdict, _ = await call_judge(
        cfg,
        api_key="k",
        system_prompt="s",
        user_prompt="u",
        output_type=Verdict,
        evaluator_name="x",
        rule=rule,
    )
    return verdict


@pytest.mark.parametrize("api_type", API_TYPES)
async def test_every_judge_api_type_takes_the_guard(dns, api_type):
    dns["judge.test"] = [PRIVATE]
    with pytest.raises(JudgeFailed, match="is not a public address"):
        await judge("http://judge.test/v1", REFUSE, api_type)


COMPLETION = (
    b'{"id":"c","object":"chat.completion","created":0,"model":"m","choices":[{"index":0,'
    b'"message":{"role":"assistant","content":"{\\"score\\": 1}"},"finish_reason":"stop"}],'
    b'"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}'
)


@pytest.fixture
async def gateway(dns):
    paths: list[bytes] = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        paths.append(head.split(b" ")[1])
        length = next(
            int(line.split(b":")[1])
            for line in head.split(b"\r\n")
            if line.lower().startswith(b"content-length")
        )
        await reader.readexactly(length)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(COMPLETION)}\r\n\r\n".encode()
            + COMPLETION
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    dns["gateway.internal"] = ["127.0.0.1"]
    yield f"http://gateway.internal:{port}", paths
    server.close()
    await server.wait_closed()


@pytest.mark.parametrize("api_type", ["openai", "litellm_proxy", "hosted_vllm"])
async def test_the_judge_reaches_a_managed_provider_at_its_base_url(gateway, api_type):
    origin, paths = gateway
    rule = EndpointRule(False, (), (f"{origin}/v1",))
    assert (await judge(f"{origin}/v1", rule, api_type)).score == 1
    assert paths == [b"/v1/chat/completions"]


async def test_the_judge_refuses_another_path_on_a_managed_origin(gateway):
    origin, paths = gateway
    rule = EndpointRule(False, (), (f"{origin}/v1",))
    with pytest.raises(BlockedEndpoint, match="is not a public address"):
        await judge(f"{origin}/key", rule)
    assert paths == []


async def test_the_judge_does_not_trust_a_managed_origin_for_another_base_url(gateway):
    origin, paths = gateway
    rule = EndpointRule(False, (), (f"{origin}/v1",))
    with pytest.raises(JudgeFailed, match="is not a public address"):
        await judge("http://other.internal.test/v1", rule)
    assert paths == []


class BlackHoleAt:
    def __init__(self, library, down: str) -> None:
        self.library = library
        self.down = down
        self.tries: list[tuple[str, float | None]] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.tries.append((host, timeout))
        if host == self.down:
            await asyncio.sleep(timeout if timeout is not None else 3600)
            raise self.library.ConnectTimeout(f"{host} never answered")
        return Stream([])

    async def sleep(self, seconds: float) -> None:
        return None


@pytest.mark.parametrize(
    ("library", "backend_class"),
    [(httpcore2, GuardedBackend), (httpcore, GuardedHttpcoreBackend)],
    ids=["httpx2", "httpx"],
)
@pytest.mark.parametrize("timeout", [60.0, None])
async def test_a_black_holed_address_holds_only_the_short_fallback_timeout(
    two_addresses, monkeypatch, library, backend_class, timeout
):
    monkeypatch.setattr(guarded, "FALLBACK_CONNECT_SECONDS", 0.05)
    inner = BlackHoleAt(library, PUBLIC)
    backend = backend_class(REFUSE, frozenset(), inner)

    started = asyncio.get_running_loop().time()
    await backend.connect_tcp("public.test", 80, timeout=timeout)

    assert asyncio.get_running_loop().time() - started < 1
    assert inner.tries == [(PUBLIC, 0.05), (SECOND, timeout)]
