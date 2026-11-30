import pytest

from evalkit.db.models import TenantSettings
from tests.api.native_api import api_env, login_as
from tests.fake_agents import JUDGE_URL
from tests.fake_harness import FakeHarness

RUN = {"dataset": "finance@canonical", "agent": "fake@canonical"}


@pytest.fixture
async def api(tmp_path, stub_judges, session_factory):
    async with api_env(tmp_path, session_factory, FakeHarness()) as (client, _env):
        yield client


async def test_admins_manage_providers_and_keys_stay_hidden(api):
    alice = await login_as(api, "alice", "password")
    body = {"name": "openai", "base_url": "https://api.openai.com/v1", "api_key": "sk-secret"}
    assert (await alice.post("/api/llm-providers", json=body)).status_code == 403
    created = await api.post("/api/llm-providers", json=body)
    assert created.status_code == 200, created.text
    assert created.json() == {
        "name": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_type": "openai",
        "has_api_key": True,
        "archived": False,
    }
    listed = await alice.get("/api/llm-providers")
    assert "sk-secret" not in listed.text
    assert {p["name"] for p in listed.json()} == {"judge", "openai"}
    assert (await api.post("/api/llm-providers", json=body)).status_code == 409
    moved = await api.patch("/api/llm-providers/openai", json={"base_url": "https://o2/v1"})
    assert moved.json()["has_api_key"] is False
    in_use = await api.post("/api/llm-providers/judge/archive")
    assert in_use.status_code == 409 and "default judge" in in_use.json()["detail"]
    await alice.aclose()


async def test_the_default_judge_is_set_by_admins(api):
    alice = await login_as(api, "alice", "password")
    judge = (await alice.get("/api/judge-default")).json()
    assert judge == {
        "provider": "judge",
        "model": "judge-model",
        "params": {},
    }
    new = {**judge, "model": "bigger"}
    assert (await alice.put("/api/judge-default", json=new)).status_code == 403
    assert (await api.put("/api/judge-default", json=new)).json()["model"] == "bigger"
    unknown = await api.put("/api/judge-default", json={**new, "provider": "nope"})
    assert unknown.status_code == 404
    by_url = await api.put("/api/judge-default", json={"base_url": JUDGE_URL, "model": "m"})
    assert by_url.status_code == 400 and "provider" in by_url.json()["detail"]
    await alice.aclose()


async def test_server_runs_need_a_registered_provider_judge_and_a_default(api, session_factory):
    by_url = await api.post(
        "/api/experiments", json={**RUN, "judge": {"base_url": JUDGE_URL, "model": "m"}}
    )
    assert by_url.status_code == 400
    assert "not a base_url" in by_url.json()["detail"]
    unregistered = await api.post(
        "/api/experiments", json={**RUN, "judge": {"provider": "other", "model": "m"}}
    )
    assert unregistered.status_code == 400
    assert (
        "other is not a registered LLM provider; registered: judge"
        in (unregistered.json()["detail"])
    )
    async with session_factory() as session:
        tenant = await session.get(TenantSettings, "default")
        assert tenant is not None
        tenant.default_judge = None
        await session.commit()
    assert (await api.get("/api/judge-default")).status_code == 404
    no_default = await api.post("/api/experiments", json=RUN)
    assert no_default.status_code == 400 and "no default judge" in no_default.json()["detail"]


async def test_keyless_endpoints_warn_but_run(api):
    await api.patch("/api/agents/fake@canonical", json={"api_key": None})
    await api.patch("/api/llm-providers/judge", json={"api_key": None})
    started = await api.post("/api/experiments", json=RUN)
    assert started.status_code == 502
    await api.patch("/api/agents/fake@canonical", json={"api_key": "client-key"})
    started = await api.post("/api/experiments", json=RUN)
    assert started.status_code == 200, started.text
    assert started.json()["warnings"] == [
        "LLM provider judge has no API key; judging with the placeholder key 'none'"
    ]


async def test_private_endpoints_are_refused_unless_allowed(api):
    api._transport.app.state.cfg.allow_private_endpoints = False  # type: ignore[attr-defined]
    blocked = await api.post(
        "/api/agents",
        json={"workspace": "canonical", "name": "meta", "harness_url": "http://169.254.169.254/"},
    )
    assert blocked.status_code == 400 and "allow_private_endpoints" in blocked.json()["detail"]
    provider = await api.post(
        "/api/llm-providers", json={"name": "local", "base_url": "http://127.0.0.1:11434/v1"}
    )
    assert provider.status_code == 400


async def test_judge_default_patch_keeps_unset_fields(api):
    await api.put(
        "/api/judge-default",
        json={"provider": "judge", "model": "judge-model", "max_tokens": 4},
    )
    patched = await api.patch("/api/judge-default", json={"model": "bigger"})
    assert patched.json()["model"] == "bigger" and patched.json()["max_tokens"] == 4


async def test_judge_concurrency_from_older_clients_is_dropped(api):
    put = await api.put(
        "/api/judge-default",
        json={"provider": "judge", "model": "judge-model", "concurrency": 4},
    )
    assert put.status_code == 200, put.text
    assert "concurrency" not in put.json()


async def test_an_empty_key_clears_it_everywhere(api):
    await api.post(
        "/api/evaluators",
        json={
            "workspace": "canonical",
            "name": "keyed",
            "kind": "score",
            "settings": {"endpoint": "http://e"},
            "api_key": "k",
        },
    )
    evaluator = await api.patch("/api/evaluators/keyed@canonical", json={"api_key": ""})
    assert evaluator.json()["has_api_key"] is False
    provider = await api.patch("/api/llm-providers/judge", json={"api_key": ""})
    assert provider.json()["has_api_key"] is False
    agent = await api.patch("/api/agents/fake@canonical", json={"api_key": ""})
    assert agent.json()["has_api_key"] is False


async def test_personal_endpoints_skip_the_private_address_check(api):
    api._transport.app.state.cfg.allow_private_endpoints = False  # type: ignore[attr-defined]
    local = {"workspace": "admin", "name": "local", "harness_url": "http://localhost:8080/v1"}
    assert (await api.post("/api/agents", json=local)).status_code == 200
    evaluator = {
        "workspace": "admin",
        "name": "local_eval",
        "kind": "score",
        "settings": {"endpoint": "http://localhost:9000/evaluate"},
    }
    assert (await api.post("/api/evaluators", json=evaluator)).status_code == 200


async def test_resume_and_evaluate_refuse_a_judge_that_is_no_longer_registered(api):
    await api.post("/api/llm-providers", json={"name": "other", "base_url": "http://other/v1"})
    started = await api.post(
        "/api/experiments", json={**RUN, "judge": {"provider": "other", "model": "m"}}
    )
    assert started.status_code == 200, started.text
    await api.post("/api/llm-providers/other/archive")
    exp_id = started.json()["id"]
    for action in ("resume", "evaluate"):
        refused = await api.post(f"/api/experiments/{exp_id}/{action}")
        assert refused.status_code == 400
        assert "other is not a registered LLM provider" in refused.json()["detail"]


async def test_editing_the_default_judges_provider_url_is_allowed(api):
    moved = await api.patch("/api/llm-providers/judge", json={"base_url": "http://judge2/v1"})
    assert moved.status_code == 200, moved.text
    assert (await api.get("/api/judge-default")).json()["provider"] == "judge"


async def test_judge_default_patch_switches_provider(api):
    await api.post("/api/llm-providers", json={"name": "other", "base_url": "http://other/v1"})
    patched = await api.patch("/api/judge-default", json={"provider": "other"})
    assert patched.json()["provider"] == "other" and patched.json()["model"] == "judge-model"


@pytest.mark.parametrize("url", ["https:/llm.example.com/v1", "llm.example.com/v1"])
async def test_a_provider_url_without_a_scheme_or_host_is_refused(api, url):
    created = await api.post("/api/llm-providers", json={"name": "typo", "base_url": url})
    assert created.status_code == 400 and url in created.json()["detail"]
    ok = await api.post(
        "/api/llm-providers", json={"name": "fine", "base_url": "https://llm.example.com/v1"}
    )
    assert ok.status_code == 200, ok.text
    edited = await api.patch("/api/llm-providers/fine", json={"base_url": url})
    assert edited.status_code == 400


@pytest.mark.parametrize("url", ["https:/phoenix.example.com", "phoenix.example.com"])
async def test_a_trace_source_url_without_a_scheme_or_host_is_refused(api, url):
    body = {"name": "typo", "provider": "phoenix", "url": url}
    created = await api.post("/api/trace-sources", json=body)
    assert created.status_code == 400 and url in created.json()["detail"]
    assert (await api.get("/api/trace-sources")).json() == []


async def test_providers_carry_an_api_type_and_judge_params_are_checked(api):
    created = await api.post(
        "/api/llm-providers",
        json={"name": "proxy", "base_url": "https://proxy.test", "api_type": "litellm_proxy"},
    )
    assert created.json()["api_type"] == "litellm_proxy"
    edited = await api.patch("/api/llm-providers/proxy", json={"api_type": "openai"})
    assert edited.json()["api_type"] == "openai"
    unknown = await api.patch("/api/llm-providers/proxy", json={"api_type": "vertex_ai"})
    assert unknown.status_code == 422
    params = await api.put(
        "/api/judge-default",
        json={"provider": "judge", "model": "m", "params": {"base_url": "https://evil.test/v1"}},
    )
    assert params.status_code == 422
