import pytest

from evalkit.core.endpoints import (
    BlockedEndpoint,
    EndpointRule,
    UnsafeUrlPart,
    check_endpoint,
    check_llm_provider_endpoint,
    check_model_name,
    check_project,
    is_managed,
)

REFUSE = EndpointRule(allow_private=False)
GATEWAY = EndpointRule(allow_private=False, trusted=("http://litellm-svc:4000/v1",))


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/v1",
        "http://10.0.0.5/v1",
        "http://192.168.1.2/v1",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/v1",
        "http://[fc00::1]/v1",
        "http://0.0.0.0/v1",
        "http://localhost/v1",
        "http://100.64.0.1/v1",
        "http://[64:ff9b::a00:1]/v1",
    ],
)
async def test_private_addresses_are_refused(url):
    with pytest.raises(BlockedEndpoint, match="allow_private_endpoints"):
        await check_endpoint(url, rule=REFUSE)


async def test_public_addresses_pass():
    await check_endpoint("https://8.8.8.8/v1", rule=REFUSE)


async def test_the_operator_can_allow_private_addresses():
    await check_endpoint("http://169.254.169.254/", rule=EndpointRule(allow_private=True))


async def test_unresolvable_hosts_are_refused():
    with pytest.raises(BlockedEndpoint, match="is not a public address"):
        await check_endpoint("http://no-such-host.invalid/v1", rule=REFUSE)


async def test_a_private_host_and_an_unknown_host_get_the_same_answer_without_an_address():
    answers = []
    for host in ("localhost", "no-such-host.invalid"):
        with pytest.raises(BlockedEndpoint) as refused:
            await check_endpoint(f"http://{host}/v1", rule=REFUSE)
        answers.append(str(refused.value).replace(host, "<host>"))
    assert answers[0] == answers[1]
    assert "127.0.0.1" not in answers[0] and "::1" not in answers[0]


@pytest.mark.parametrize(
    "url", ["http://litellm-svc:4000", "http://LiteLLM-Svc:4000/v1/chat/completions"]
)
async def test_a_trusted_origin_passes_without_resolving(url):
    await check_endpoint(url, rule=GATEWAY)


async def test_a_trusted_default_port_matches_either_spelling():
    await check_endpoint("http://gateway/v1", rule=EndpointRule(False, ("http://gateway:80",)))
    await check_endpoint("https://gateway:443/v1", rule=EndpointRule(False, ("https://gateway",)))


@pytest.mark.parametrize(
    "url",
    [
        "https://litellm-svc:4000/v1",
        "http://litellm-svc:4001/v1",
        "http://litellm-svc/v1",
        "http://litellm-svc:4000@127.0.0.1:9/v1",
    ],
)
async def test_only_the_trusted_origin_passes(url):
    with pytest.raises(BlockedEndpoint):
        await check_endpoint(url, rule=GATEWAY)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https:/phoenix.example.com", "has no host"),
        ("https://", "has no host"),
        ("phoenix.example.com", "starts with http:// or https://"),
        ("ftp://phoenix.example.com", "starts with http:// or https://"),
        ("", "starts with http:// or https://"),
    ],
)
async def test_a_url_without_a_scheme_or_host_is_refused_even_when_private_addresses_are_allowed(
    url, reason
):
    for rule in (REFUSE, EndpointRule(allow_private=True)):
        with pytest.raises(BlockedEndpoint, match=reason):
            await check_endpoint(url, rule=rule)


@pytest.mark.parametrize("url", ["http://127.0.0.1:99999", "http://127.0.0.1:0"])
async def test_a_port_outside_1_to_65535_is_refused(url):
    with pytest.raises(BlockedEndpoint, match="a port is 1 to 65535"):
        await check_endpoint(url, rule=EndpointRule(allow_private=True))


MANAGED = "http://gateway.internal:4000"
LLM_GATEWAY = EndpointRule(allow_private=False, trusted_llm=(MANAGED,))


@pytest.mark.parametrize(
    "url",
    [
        MANAGED,
        f"{MANAGED}/",
        "HTTP://GATEWAY.INTERNAL:4000",
        "http://Gateway.Internal:4000/",
    ],
)
async def test_the_exact_managed_base_url_passes_for_a_provider(url):
    assert is_managed(url, LLM_GATEWAY.trusted_llm)
    await check_llm_provider_endpoint(url, rule=LLM_GATEWAY)


@pytest.mark.parametrize(
    "url",
    [
        f"{MANAGED}/key/list",
        f"{MANAGED}/v1",
        f"{MANAGED}?x=1",
        "https://gateway.internal:4000",
        "http://gateway.internal:4001",
        "http://user@gateway.internal:4000",
        "http://169.254.169.254",
        "http://10.0.0.1",
    ],
)
async def test_any_other_url_is_not_managed_and_is_checked_as_usual(url):
    assert not is_managed(url, LLM_GATEWAY.trusted_llm)
    with pytest.raises(BlockedEndpoint):
        await check_llm_provider_endpoint(url, rule=LLM_GATEWAY)


@pytest.mark.parametrize("url", [MANAGED, "HTTP://GATEWAY.INTERNAL:4000", f"{MANAGED}/key/list"])
async def test_trusted_llm_endpoints_do_not_pass_for_other_urls(url):
    with pytest.raises(BlockedEndpoint):
        await check_endpoint(url, rule=LLM_GATEWAY)


def test_nothing_is_managed_without_trusted_llm_endpoints():
    assert not is_managed(MANAGED, ())


@pytest.mark.parametrize(
    "model", ["vertex_ai/gemini-3.8-flash", "llama3:8b", "claude@20240620", "gpt-5"]
)
def test_real_model_names_pass(model):
    check_model_name(model)


@pytest.mark.parametrize(
    "model",
    [
        "",
        "m" * 201,
        "vertex_ai/../../key/info?",
        "a//b",
        "a b",
        "/m",
        "m/",
        "./m",
        "m#x",
        "m%2f",
        "m\\x",
        "m\nx",
    ],
)
def test_model_names_that_could_leave_their_path_are_refused(model):
    with pytest.raises(UnsafeUrlPart):
        check_model_name(model)


@pytest.mark.parametrize("project", ["research-agent", "my project", "team.prod", "a:b"])
def test_project_names_pass(project):
    check_project(project)


@pytest.mark.parametrize(
    "project", ["", "p" * 201, "..", ".", "../../x", "..%2f..%2fx", "a/b", "a\\b", "a?b", "a#b"]
)
def test_project_names_that_could_leave_their_path_are_refused(project):
    with pytest.raises(UnsafeUrlPart):
        check_project(project)
