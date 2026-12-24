import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import typer

from evalkit.cli.client import ApiClient, ApiError
from evalkit.cli.traces_commands import MAPPING_HELP, load_mapping
from evalkit.client import links
from evalkit.client.api import encode
from evalkit.contracts.harness import Provides
from evalkit.contracts.notes import API_TYPE_NOTE, ENDPOINT_NOTE, JUDGE_MODEL_NOTE
from evalkit.core.agents import explicit
from evalkit.core.workspace import parse_reference

workspaces_app = typer.Typer(no_args_is_help=True, help="Workspaces and their members.")
members_app = typer.Typer(no_args_is_help=True, help="Writers and reviewers of a shared workspace.")
workspaces_app.add_typer(members_app, name="members")
agents_app = typer.Typer(no_args_is_help=True, help="Agents: create, edit, list, archive.")
TRACE_SOURCES_NOTE = (
    "evalkit imports traces from trace sources. Supported today: Phoenix and Langfuse. "
    "For another, file a GitHub issue: https://github.com/inferedge-ai/evalkit/issues"
)
trace_sources_app = typer.Typer(
    no_args_is_help=True,
    help=f"Third-party trace stores for evalkit traces import (admin only). {TRACE_SOURCES_NOTE}",
)
evaluators_app = typer.Typer(
    no_args_is_help=True, help="Remote evaluators (Custom Evaluator API endpoints) per workspace."
)
llm_providers_app = typer.Typer(
    no_args_is_help=True,
    help="LLM providers: the endpoints the server's judge calls, each with an API type "
    "(admin only).",
)
judge_default_app = typer.Typer(
    no_args_is_help=True, help="The judge experiments use unless they pick their own."
)

API_KEY_ENV = typer.Option(
    None,
    "--api-key-env",
    help="Env var on this machine that holds the API key; the key is sent once and "
    "stored encrypted.",
)


def parse_params(pairs: list[str]) -> dict:
    params = {}
    for pair in pairs:
        key, sep, text = pair.partition("=")
        if not sep or not key:
            raise ApiError(f"--param takes key=value, got {pair!r}")
        try:
            params[key] = json.loads(text)
        except json.JSONDecodeError:
            params[key] = text
    return params


CLEAR_API_KEY = typer.Option(False, "--clear-api-key", help="Remove the stored API key.")

ROLE = typer.Option(..., "--role", help="writer or reviewer.")


def _check_schema_file(path: Path | None) -> Path | None:
    if path is None:
        return None
    try:
        schema = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(schema, dict):
        raise typer.BadParameter(f"{path} must hold a JSON object")
    return path


TRACE_SOURCE = typer.Option(
    None,
    "--trace-source",
    help="A trace source (evalkit trace-sources list) the agent sends its spans to. "
    "Experiments then import each run's session from it; needs --project. OTel agents only.",
)
PROJECT = typer.Option(None, "--project", help="The agent's project in --trace-source.")
TRACE_FILTER = typer.Option(
    None,
    "--trace-filter",
    help="The trace store's own query that picks the agent's traces. Needs --trace-source. "
    "Langfuse: a filter JSON array, e.g. "
    '\'[{"type": "string", "column": "traceName", "operator": "=", "value": "my-agent"}]\'. '
    "Phoenix: a trace filter expression, e.g. \"metadata['agent'] == 'my-agent'\". "
    "The links to both query languages are in this command's description.",
)
IMPORT_SETTLE = typer.Option(
    None,
    "--import-settle",
    help="Seconds without a new span before an imported session counts as complete (15).",
)
IMPORT_WAIT = typer.Option(
    None, "--import-wait", help="Seconds to wait for an imported session to complete (120)."
)
CONVERSATION_TIMEOUT = typer.Option(
    None,
    "--conversation-timeout",
    help="Seconds a conversation case may take over all its turns, at least 1 (3600). "
    "Each turn still stops at --run-timeout.",
)
APP_RUNS_CRON = typer.Option(
    None,
    "--app-runs-cron",
    help="When the server stores this agent's new app runs: a cron expression of five "
    'fields, in UTC ("*/5 * * * *").',
)
APP_RUNS_PER_PASS = typer.Option(
    None,
    "--app-runs-per-pass",
    help="The most app runs one pass stores from the harness (100; 1000 at most).",
)
APP_RUNS_SINCE = typer.Option(
    None,
    "--app-runs-since",
    help="Store app runs from this time on: an ISO 8601 time, UTC when it names no zone, "
    "e.g. 2026-11-20T00:00:00Z. Default on create: one day ago. On edit, an earlier time "
    "makes the next pass go back to it.",
)
INPUT_SCHEMA = typer.Option(
    None,
    "--input-schema",
    callback=_check_schema_file,
    exists=True,
    dir_okay=False,
    help="JSON Schema file every case input must pass; code-driven agents only. Default: "
    "an object with a required string question.",
)


BOOLS = ("true", "false")


def _provides(pairs: list[str]) -> dict[str, bool | list[str]] | None:
    if not pairs:
        return None
    parsed: dict[str, bool | list[str]] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        field = Provides.model_fields.get(key)
        if sep and field is not None and field.annotation == list[str] and value not in BOOLS:
            parsed[key] = [name.strip() for name in value.split(",") if name.strip()]
        elif sep and value in BOOLS and (field is None or field.annotation is bool):
            parsed[key] = value == "true"
        else:
            raise ApiError(
                f"--provides takes key=true, key=false or a tool list such as "
                f"user_input_tools=a,b, got {pair!r}"
            )
    return parsed


def _settings(
    values: dict[str, int | str | None], provides: list[str], input_schema: Path | None
) -> dict:
    settings: dict = {key: value for key, value in values.items() if value is not None}
    flags = _provides(provides)
    if flags is not None:
        settings["provides"] = flags
    if input_schema is not None:
        settings["input_schema"] = json.loads(input_schema.read_text())
    return settings


def _app_runs_since(text: str | None) -> dict:
    if text is None:
        return {}
    # A time typed wrong is the user's to fix: typer prints it as a usage error.
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise typer.BadParameter(
            f"{text!r} is not an ISO 8601 time, such as 2026-11-20T00:00:00Z",
            param_hint="--app-runs-since",
        ) from exc
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return {"app_runs_since": aware.isoformat()}


def _print_agent(agent: dict, server_url: str, mapping_note: str | None = None) -> None:
    typer.echo(f"{agent['ref']}  ({agent['workspace_type']}, driven by {agent['driver']})")
    typer.echo(f"  harness_url        {agent['harness_url'] or '-'}")
    typer.echo(f"  trajectory_source  {agent['trajectory_source']}")
    typer.echo(f"  repo_url           {agent['repo_url'] or '-'}")
    for key, value in agent["settings"].items():
        if key == "input_schema" and value is None and agent["harness_url"] is None:
            value = "default (a required string question)"
        elif isinstance(value, dict) and key == "input_schema":
            value = json.dumps(value)
        typer.echo(f"  {key:<18} {'-' if value is None else value}")
    if agent.get("app_runs_stored_until"):
        typer.echo(f"  app runs stored until  {agent['app_runs_stored_until']}")
    if agent["workspace_type"] == "shared":
        typer.echo(f"  api key            {'set' if agent['has_api_key'] else 'not set'}")
    if agent["archived"]:
        typer.echo("  archived")
    if mapping_note is not None:
        typer.echo(f"  mapping            {mapping_note}")
    typer.echo(f"link: {links.build_agent_url(server_url, agent['ref'])}")


def register(
    app: typer.Typer, client_factory: Callable[[], ApiClient], whoami: Callable[[], str]
) -> None:
    app.add_typer(workspaces_app, name="workspaces")
    app.add_typer(agents_app, name="agents")
    app.add_typer(evaluators_app, name="evaluators")
    app.add_typer(trace_sources_app, name="trace-sources")
    app.add_typer(llm_providers_app, name="llm-providers")
    app.add_typer(judge_default_app, name="judge-default")

    def env_value(name: str | None) -> str | None:
        if name is None:
            return None
        if name not in os.environ:
            raise ApiError(f"--api-key-env names {name}, which is not set")
        return os.environ[name]

    def provider_address(row: dict) -> str:
        return "managed" if row.get("managed") else row["base_url"]

    def key_change(api_key_env: str | None, clear: bool) -> dict:
        if api_key_env is not None and clear:
            raise ApiError("pass --api-key-env or --clear-api-key, not both")
        if clear:
            return {"api_key": None}
        if api_key_env is not None:
            return {"api_key": env_value(api_key_env)}
        return {}

    @trace_sources_app.command("create")
    def trace_sources_create(
        name: str,
        url: str = typer.Option(..., "--url", help=ENDPOINT_NOTE),
        provider: str = typer.Option("phoenix", "--provider", help="phoenix or langfuse."),
        api_key_env: str | None = typer.Option(
            None,
            "--api-key-env",
            help="Env var on this machine that holds the API key. For Langfuse it holds the "
            "public key and secret key joined with a colon: pk-lf-...:sk-lf-...",
        ),
    ):
        """Register a trace source. The key is sent once and stored encrypted. evalkit imports
        traces from trace sources. Supported today: Phoenix and Langfuse. For another, file a
        GitHub issue: https://github.com/inferedge-ai/evalkit/issues

        Examples: evalkit trace-sources create phx --url https://phx --api-key-env PHX_KEY;
        evalkit trace-sources create lf --provider langfuse --url https://cloud.langfuse.com
        --api-key-env LANGFUSE_KEYS
        """
        body = {"name": name, "provider": provider, "url": url, "api_key": env_value(api_key_env)}
        created = client_factory().post("/api/trace-sources", json=body).json()
        typer.echo(f"created trace source {created['name']} ({created['provider']})")

    @trace_sources_app.command("edit")
    def trace_sources_edit(
        name: str,
        url: str | None = typer.Option(None, "--url", help=ENDPOINT_NOTE),
        api_key_env: str | None = typer.Option(None, "--api-key-env"),
    ):
        """Change a trace source's URL or key.

        Example: evalkit trace-sources edit phx --url https://x
        """
        body = {"url": url, "api_key": env_value(api_key_env)}
        client_factory().patch(f"/api/trace-sources/{encode(name)}", json=body)
        typer.echo(f"edited trace source {name}")

    @trace_sources_app.command("list")
    def trace_sources_list():
        """List trace sources; keys are never shown. Example: evalkit trace-sources list"""
        for row in client_factory().get("/api/trace-sources").json():
            typer.echo(f"{row['name']:<24} {row['provider']:<8} {row['url']}")

    @trace_sources_app.command("archive")
    def trace_sources_archive(name: str):
        """Archive a trace source. Example: evalkit trace-sources archive phoenix-prod"""
        client_factory().post(f"/api/trace-sources/{encode(name)}/archive")
        typer.echo(f"archived trace source {name}")

    @evaluators_app.command("create")
    def evaluators_create(
        name: str,
        endpoint: str = typer.Option(..., "--endpoint", help=ENDPOINT_NOTE),
        kind: str = typer.Option("score", "--kind", help="score or gauge."),
        timeout: int = typer.Option(120, "--timeout", help="Seconds."),
        workspace: str | None = typer.Option(
            None, "--workspace", help="Default: your personal workspace."
        ),
        api_key_env: str | None = API_KEY_ENV,
    ):
        """Register a remote evaluator. In a shared workspace its key is stored on the
        server (--api-key-env); in your personal workspace it goes in evalkit.yaml
        credentials.evaluators.

        Runs score with the evaluators in the agent's workspace.
        Example: evalkit evaluators create compliance --workspace dev --endpoint https://x/eval
        """
        body = {
            "workspace": workspace or whoami(),
            "name": name,
            "kind": kind,
            "settings": {"endpoint": endpoint, "timeout_seconds": timeout},
            **key_change(api_key_env, False),
        }
        created = client_factory().post("/api/evaluators", json=body).json()
        typer.echo(f"created {created['ref']} ({created['kind']})")

    @evaluators_app.command("edit")
    def evaluators_edit(
        ref: str,
        endpoint: str | None = typer.Option(None, "--endpoint", help=ENDPOINT_NOTE),
        timeout: int | None = typer.Option(None, "--timeout"),
        api_key_env: str | None = API_KEY_ENV,
        clear_api_key: bool = CLEAR_API_KEY,
    ):
        """Change a remote evaluator's endpoint, timeout or API key. A new endpoint clears
        the stored key unless --api-key-env sets one in the same call.

        Example: evalkit evaluators edit compliance@dev --api-key-env COMPLIANCE_KEY
        """
        resolved = ref_of(ref)
        client = client_factory()
        current = client.get(f"/api/evaluators/{encode(resolved)}").json()
        settings = {
            **current["settings"],
            **{
                k: v
                for k, v in {"endpoint": endpoint, "timeout_seconds": timeout}.items()
                if v is not None
            },
        }
        edited = client.patch(
            f"/api/evaluators/{encode(resolved)}",
            json={"settings": settings, **key_change(api_key_env, clear_api_key)},
        )
        typer.echo(f"edited {edited.json()['ref']}")

    @evaluators_app.command("show")
    def evaluators_show(ref: str):
        """Show a remote evaluator. Example: evalkit evaluators show compliance@dev"""
        row = client_factory().get(f"/api/evaluators/{encode(ref_of(ref))}").json()
        typer.echo(f"{row['ref']}  ({row['kind']})")
        typer.echo(f"  endpoint  {row['settings']['endpoint']}")
        typer.echo(f"  timeout   {row['settings']['timeout_seconds']}s")
        typer.echo(f"  api key   {'set' if row['has_api_key'] else 'not set'}")
        if row["archived"]:
            typer.echo("  archived")

    @evaluators_app.command("list")
    def evaluators_list(workspace: str | None = typer.Option(None, "--workspace")):
        """List remote evaluators. Example: evalkit evaluators list --workspace dev"""
        params = {"workspace": workspace} if workspace else {}
        for row in client_factory().get("/api/evaluators", params=params).json():
            typer.echo(f"{row['ref']:<32} {row['kind']:<6} {row['settings']['endpoint']}")

    @evaluators_app.command("archive")
    def evaluators_archive(ref: str):
        """Archive a remote evaluator. Example: evalkit evaluators archive compliance@dev"""
        resolved = ref_of(ref)
        client_factory().post(f"/api/evaluators/{encode(resolved)}/archive")
        typer.echo(f"archived {resolved}")

    @evaluators_app.command("restore")
    def evaluators_restore(ref: str):
        """Restore an archived remote evaluator.

        Example: evalkit evaluators restore compliance@dev
        """
        resolved = ref_of(ref)
        client_factory().post(f"/api/evaluators/{encode(resolved)}/restore")
        typer.echo(f"restored {resolved}")

    @llm_providers_app.command("create")
    def llm_providers_create(
        name: str,
        base_url: str = typer.Option(..., "--base-url", help=ENDPOINT_NOTE),
        api_type: str = typer.Option("openai", "--api-type", help=API_TYPE_NOTE),
        api_key_env: str | None = API_KEY_ENV,
    ):
        """Register an LLM provider (admin).

        Example: evalkit llm-providers create proxy --base-url http://litellm:4000
        --api-type litellm_proxy --api-key-env LITELLM_KEY
        """
        body = {
            "name": name,
            "base_url": base_url,
            "api_type": api_type,
            **key_change(api_key_env, False),
        }
        created = client_factory().post("/api/llm-providers", json=body).json()
        typer.echo(f"created LLM provider {created['name']} ({provider_address(created)})")

    @llm_providers_app.command("edit")
    def llm_providers_edit(
        name: str,
        base_url: str | None = typer.Option(None, "--base-url", help=ENDPOINT_NOTE),
        api_type: str | None = typer.Option(None, "--api-type", help=API_TYPE_NOTE),
        api_key_env: str | None = API_KEY_ENV,
        clear_api_key: bool = CLEAR_API_KEY,
    ):
        """Change a provider's base URL, API type or API key (admin). A new base URL
        clears the stored key unless --api-key-env sets one in the same call.

        Example: evalkit llm-providers edit openai --api-key-env OPENAI_API_KEY
        """
        body = {
            "base_url": base_url,
            "api_type": api_type,
            **key_change(api_key_env, clear_api_key),
        }
        client_factory().patch(f"/api/llm-providers/{encode(name)}", json=body)
        typer.echo(f"edited LLM provider {name}")

    @llm_providers_app.command("list")
    def llm_providers_list(
        archived: bool = typer.Option(False, "--archived", help="Include archived providers."),
    ):
        """List LLM providers; keys are never shown. Example: evalkit llm-providers list"""
        rows = client_factory().get("/api/llm-providers", params={"include_archived": archived})
        for row in rows.json():
            key = "key set" if row["has_api_key"] else "no key"
            state = "archived" if row["archived"] else ""
            typer.echo(
                f"{row['name']:<24} {provider_address(row):<40} {row['api_type']:<14} "
                f"{key:<8} {state}"
            )

    @llm_providers_app.command("show")
    def llm_providers_show(name: str):
        """Show an LLM provider. Example: evalkit llm-providers show openai"""
        row = client_factory().get(f"/api/llm-providers/{encode(name)}").json()
        typer.echo(row["name"])
        typer.echo(f"  base_url  {provider_address(row)}")
        typer.echo(f"  api type  {row['api_type']}")
        typer.echo(f"  api key   {'set' if row['has_api_key'] else 'not set'}")
        if row["archived"]:
            typer.echo("  archived")

    @llm_providers_app.command("archive")
    def llm_providers_archive(name: str):
        """Archive an LLM provider (admin). Example: evalkit llm-providers archive openai"""
        client_factory().post(f"/api/llm-providers/{encode(name)}/archive")
        typer.echo(f"archived LLM provider {name}")

    @llm_providers_app.command("restore")
    def llm_providers_restore(name: str):
        """Restore an archived LLM provider (admin).

        Example: evalkit llm-providers restore openai
        """
        client_factory().post(f"/api/llm-providers/{encode(name)}/restore")
        typer.echo(f"restored LLM provider {name}")

    @judge_default_app.command("show")
    def judge_default_show():
        """Show the default judge. Example: evalkit judge-default show"""
        for key, value in client_factory().get("/api/judge-default").json().items():
            typer.echo(f"{key:<18} {json.dumps(value) if isinstance(value, dict) else value}")

    @judge_default_app.command("set")
    def judge_default_set(
        provider: str = typer.Option(..., "--provider", help="An LLM provider name."),
        model: str = typer.Option(..., "--model", help=JUDGE_MODEL_NOTE),
        effort: str | None = typer.Option(
            None, "--effort", help="Reasoning effort. Default: not sent."
        ),
        max_tokens: int | None = typer.Option(
            None, "--max-tokens", help="The most tokens one judge reply may use. Default: not sent."
        ),
        param: list[str] = typer.Option(
            [],
            "--param",
            help="Another parameter for the model, as key=value; repeatable. The value is read "
            "as JSON when it parses (0, true, 0.2), otherwise as text.",
        ),
    ):
        """Set the judge experiments use unless they pick their own (admin). Options you
        leave out are not sent to the model.

        Example: evalkit judge-default set --provider openai --model gpt-5 --effort low
        """
        client = client_factory()
        address = provider_address(client.get(f"/api/llm-providers/{encode(provider)}").json())
        judge = {
            "provider": provider,
            "model": model,
            "reasoning_effort": effort,
            "max_tokens": max_tokens,
            "params": parse_params(param),
        }
        client.put("/api/judge-default", json=judge)
        typer.echo(f"default judge: {model} on {provider} ({address})")

    def ref_of(text: str) -> str:
        try:
            return explicit(parse_reference(text, whoami()))
        except ValueError as exc:
            raise ApiError(str(exc)) from exc

    @agents_app.command("create")
    def agents_create(
        name: str,
        workspace: str | None = typer.Option(
            None, "--workspace", help="Default: your personal workspace."
        ),
        harness_url: str | None = typer.Option(
            None,
            "--harness-url",
            help=f"Omit for a code-driven agent (SDK runs only). {ENDPOINT_NOTE}",
        ),
        trajectory_source: str = typer.Option("atif", "--trajectory-source", help="atif or otel."),
        mapping: str | None = typer.Option(
            None,
            "--mapping",
            help=f"Span mapping; required with --trajectory-source otel. {MAPPING_HELP}",
        ),
        repo_url: str | None = typer.Option(None, "--repo-url"),
        max_concurrent_runs: int | None = typer.Option(None, "--max-concurrent-runs"),
        run_timeout: int | None = typer.Option(None, "--run-timeout"),
        conversation_timeout: int | None = CONVERSATION_TIMEOUT,
        poll_interval: int | None = typer.Option(None, "--poll-interval"),
        stop_grace: int | None = typer.Option(None, "--stop-grace"),
        trajectory_wait: int | None = typer.Option(None, "--trajectory-wait"),
        trace_source: str | None = TRACE_SOURCE,
        project: str | None = PROJECT,
        trace_filter: str | None = TRACE_FILTER,
        import_settle: int | None = IMPORT_SETTLE,
        import_wait: int | None = IMPORT_WAIT,
        app_runs_cron: str | None = APP_RUNS_CRON,
        app_runs_per_pass: int | None = APP_RUNS_PER_PASS,
        app_runs_since: str | None = APP_RUNS_SINCE,
        provides: list[str] = typer.Option(
            [], "--provides", help="key=true|false, or a tool list key=a,b; repeatable."
        ),
        input_schema: Path | None = INPUT_SCHEMA,
        api_key_env: str | None = API_KEY_ENV,
    ):
        """Create an agent. In a shared workspace its key is stored on the server
        (--api-key-env); in your personal workspace it goes in evalkit.yaml
        credentials.agents.

        Examples: evalkit agents create ouragent --workspace dev --harness-url https://agent/evalkit/v1;
        evalkit agents create myagent --trajectory-source otel --mapping openinference;
        evalkit agents create myagent --trajectory-source otel --mapping openinference
        --trace-source phoenix --project myagent

        Trace filter syntax. Langfuse:
        https://langfuse.com/docs/api-and-data-platform/features/observations-api#observations-filters
        Phoenix: https://arize.com/docs/phoenix/tracing/how-to-tracing/filter-expressions#trace-filters
        """
        settings = _settings(
            {
                "max_concurrent_runs": max_concurrent_runs,
                "run_timeout_seconds": run_timeout,
                "conversation_timeout_seconds": conversation_timeout,
                "poll_interval_seconds": poll_interval,
                "stop_grace_seconds": stop_grace,
                "trajectory_wait_seconds": trajectory_wait,
                "trace_source": trace_source,
                "project": project,
                "trace_filter": trace_filter,
                "import_settle_seconds": import_settle,
                "import_wait_seconds": import_wait,
                "app_runs_cron": app_runs_cron,
                "app_runs_per_pass": app_runs_per_pass,
            },
            provides,
            input_schema,
        )
        body = {
            "workspace": workspace or whoami(),
            "name": name,
            "harness_url": harness_url,
            "trajectory_source": trajectory_source,
            "repo_url": repo_url,
            "settings": settings,
            "mapping": load_mapping(mapping) if mapping else None,
            **key_change(api_key_env, False),
            **_app_runs_since(app_runs_since),
        }
        client = client_factory()
        note = f"v1, active (from {Path(mapping).name})" if mapping else None
        _print_agent(client.post("/api/agents", json=body).json(), client.server_url, note)

    @agents_app.command("edit")
    def agents_edit(
        ref: str,
        harness_url: str | None = typer.Option(None, "--harness-url", help=ENDPOINT_NOTE),
        repo_url: str | None = typer.Option(None, "--repo-url"),
        trajectory_source: str | None = typer.Option(
            None, "--trajectory-source", help="atif or otel."
        ),
        mapping: str | None = typer.Option(
            None,
            "--mapping",
            help="Span mapping, made the active version. Needed to switch to otel "
            f"unless the agent already has an active mapping. {MAPPING_HELP}",
        ),
        max_concurrent_runs: int | None = typer.Option(None, "--max-concurrent-runs"),
        run_timeout: int | None = typer.Option(None, "--run-timeout"),
        conversation_timeout: int | None = CONVERSATION_TIMEOUT,
        poll_interval: int | None = typer.Option(None, "--poll-interval"),
        stop_grace: int | None = typer.Option(None, "--stop-grace"),
        trajectory_wait: int | None = typer.Option(None, "--trajectory-wait"),
        trace_source: str | None = TRACE_SOURCE,
        project: str | None = PROJECT,
        trace_filter: str | None = TRACE_FILTER,
        import_settle: int | None = IMPORT_SETTLE,
        import_wait: int | None = IMPORT_WAIT,
        app_runs_cron: str | None = APP_RUNS_CRON,
        app_runs_per_pass: int | None = APP_RUNS_PER_PASS,
        app_runs_since: str | None = APP_RUNS_SINCE,
        provides: list[str] = typer.Option(
            [], "--provides", help="key=true|false, or a tool list key=a,b; repeatable."
        ),
        input_schema: Path | None = INPUT_SCHEMA,
        clear_input_schema: bool = typer.Option(
            False, "--clear-input-schema", help="Go back to the default input schema."
        ),
        clear_trace_source: bool = typer.Option(
            False,
            "--clear-trace-source",
            help="Stop reading trajectories from a trace source; use the collector again.",
        ),
        api_key_env: str | None = API_KEY_ENV,
        clear_api_key: bool = CLEAR_API_KEY,
    ):
        """Change an agent's harness URL, API key, repo URL, trajectory source or settings;
        other values stay. A new harness URL clears the stored key unless --api-key-env
        sets one in the same call. Switching the trajectory source is refused while one of
        the agent's experiments is running; experiments that already ran keep the source
        they ran with.

        Example: evalkit agents edit mybot --trajectory-source otel --mapping gen_ai

        Trace filter syntax. Langfuse:
        https://langfuse.com/docs/api-and-data-platform/features/observations-api#observations-filters
        Phoenix: https://arize.com/docs/phoenix/tracing/how-to-tracing/filter-expressions#trace-filters
        """
        path = f"/api/agents/{encode(ref_of(ref))}"
        client = client_factory()
        current = client.get(path).json()
        changed = _settings(
            {
                "max_concurrent_runs": max_concurrent_runs,
                "run_timeout_seconds": run_timeout,
                "conversation_timeout_seconds": conversation_timeout,
                "poll_interval_seconds": poll_interval,
                "stop_grace_seconds": stop_grace,
                "trajectory_wait_seconds": trajectory_wait,
                "trace_source": trace_source,
                "project": project,
                "trace_filter": trace_filter,
                "import_settle_seconds": import_settle,
                "import_wait_seconds": import_wait,
                "app_runs_cron": app_runs_cron,
                "app_runs_per_pass": app_runs_per_pass,
            },
            provides,
            input_schema,
        )
        if clear_input_schema:
            if input_schema is not None:
                raise ApiError("pass --input-schema or --clear-input-schema, not both")
            changed["input_schema"] = None
        if clear_trace_source:
            if trace_source is not None or project is not None or trace_filter is not None:
                raise ApiError("pass --trace-source and --project, or --clear-trace-source")
            changed["trace_source"] = changed["project"] = changed["trace_filter"] = None
        body: dict = {"settings": {**current["settings"], **changed}}
        if harness_url is not None:
            body["harness_url"] = harness_url
        if repo_url is not None:
            body["repo_url"] = repo_url
        if trajectory_source is not None:
            body["trajectory_source"] = trajectory_source
        if mapping is not None:
            body["mapping"] = load_mapping(mapping)
        body.update(key_change(api_key_env, clear_api_key))
        body.update(_app_runs_since(app_runs_since))
        _print_agent(client.patch(path, json=body).json(), client.server_url)

    @agents_app.command("show")
    def agents_show(ref: str):
        """Show an agent's settings. Example: evalkit agents show ouragent@dev"""
        client = client_factory()
        _print_agent(client.get(f"/api/agents/{encode(ref_of(ref))}").json(), client.server_url)

    @agents_app.command("list")
    def agents_list(
        workspace: str | None = typer.Option(None, "--workspace"),
        archived: bool = typer.Option(False, "--archived", help="Include archived agents."),
    ):
        """List agents. Example: evalkit agents list --workspace dev"""
        params: dict = {"include_archived": archived}
        if workspace:
            params["workspace"] = workspace
        found = client_factory().get("/api/agents", params=params).json()
        for agent in found:
            state = "archived" if agent["archived"] else ""
            typer.echo(
                f"{agent['ref']:<32} {agent['driver']:<7} {agent['trajectory_source']:<5} "
                f"{agent['harness_url'] or '-'} {state}"
            )
        if found:
            typer.echo("evalkit agents show <agent> shows one agent and its link")

    @agents_app.command("archive")
    def agents_archive(ref: str):
        """Archive an agent: it no longer runs; its runs and results stay. Undo it with
        evalkit agents restore.

        Example: evalkit agents archive ouragent@dev
        """
        resolved = ref_of(ref)
        client = client_factory()
        client.post(f"/api/agents/{encode(resolved)}/archive")
        typer.echo(f"archived {resolved}")
        typer.echo(f"link: {links.build_agent_url(client.server_url, resolved)}")

    @agents_app.command("restore")
    def agents_restore(ref: str):
        """Restore an archived agent, so it can run again.

        Example: evalkit agents restore ouragent@dev
        """
        resolved = ref_of(ref)
        client = client_factory()
        client.post(f"/api/agents/{encode(resolved)}/restore")
        typer.echo(f"restored {resolved}")
        typer.echo(f"link: {links.build_agent_url(client.server_url, resolved)}")

    @workspaces_app.command("list")
    def workspaces_list(
        archived: bool = typer.Option(False, "--archived", help="Include archived workspaces."),
    ):
        """List workspaces. Example: evalkit workspaces list"""
        rows = client_factory().get("/api/workspaces", params={"include_archived": archived})
        for ws in rows.json():
            state = "archived" if ws["archived"] else ""
            owner = ws["owner"] or "-"
            if ws["promotes_to"]:
                link = f"promotes to {ws['promotes_to']}"
            elif ws["promoted_from"]:
                link = f"promoted from {ws['promoted_from']}"
            else:
                link = ""
            typer.echo(
                f"{ws['name']:<24} {ws['type']:<9} owner {owner:<16} {link:<30} {state}".rstrip()
            )

    @workspaces_app.command("create")
    def workspaces_create(name: str):
        """Create a shared workspace (admin only). Example: evalkit workspaces create dev"""
        client_factory().post("/api/workspaces", json={"name": name})
        typer.echo(f"created @{name}")

    @workspaces_app.command("rename")
    def workspaces_rename(name: str, new_name: str):
        """Rename a shared workspace (admin only). Example: evalkit workspaces rename dev staging"""
        body = client_factory().patch(f"/api/workspaces/{name}", json={"name": new_name}).json()
        typer.echo(f"renamed @{name} to @{new_name}; now update:")
        for line in body["update"]:
            typer.echo(f"  - {line}")

    @workspaces_app.command("promote-to")
    def workspaces_promote_to(
        source: str,
        target: str | None = typer.Argument(None, help="The promotion target workspace."),
        none: bool = typer.Option(False, "--none", help="Clear the link."),
    ):
        """Make TARGET the promotion target of SOURCE (admin only).

        Cases approved in a suite of SOURCE land, approved, in the same-named suite of
        TARGET. TARGET is then fed by promotion only: syncs and review decisions there
        are refused. One target per source, no chains.
        Example: evalkit workspaces promote-to dev prod · evalkit workspaces promote-to dev --none
        """
        if none == (target is not None):
            raise ApiError("pass a target workspace or --none")
        body = (
            client_factory().patch(f"/api/workspaces/{source}", json={"promotes_to": target}).json()
        )
        typer.echo(f"{source} promotes to {body['promotes_to'] or '-'}")
        for line in body["update"]:
            typer.echo(f"  update: {line}")

    @workspaces_app.command("archive")
    def workspaces_archive(name: str):
        """Archive a workspace: it can no longer be written to.

        Admins archive shared workspaces; a user may archive their own.
        Example: evalkit workspaces archive dev
        """
        client_factory().post(f"/api/workspaces/{name}/archive")
        typer.echo(f"archived @{name}")

    @workspaces_app.command("restore")
    def workspaces_restore(name: str):
        """Restore an archived workspace. Example: evalkit workspaces restore dev"""
        client_factory().post(f"/api/workspaces/{name}/restore")
        typer.echo(f"restored @{name}")

    @members_app.command("list")
    def members_list(
        workspace: str,
        role: str | None = typer.Option(None, "--role", help="writer or reviewer."),
    ):
        """List a workspace's members. Example: evalkit workspaces members list dev"""
        params = {"role": role} if role else {}
        for m in client_factory().get(f"/api/workspaces/{workspace}/members", params=params).json():
            typer.echo(f"{m['username']:<24} {m['role']:<9} granted by {m['granted_by']}")

    @members_app.command("add")
    def members_add(workspace: str, username: str, role: str = ROLE):
        """Grant a role on a shared workspace (admin only).

        Example: evalkit workspaces members add dev alice --role reviewer
        """
        client_factory().post(
            f"/api/workspaces/{workspace}/members", json={"username": username, "role": role}
        )
        typer.echo(f"{username} is a {role} of @{workspace}")

    @members_app.command("remove")
    def members_remove(workspace: str, username: str, role: str = ROLE):
        """Revoke a role (admin only).

        Example: evalkit workspaces members remove dev alice --role reviewer
        """
        client_factory().delete(f"/api/workspaces/{workspace}/members/{username}/{role}")
        typer.echo(f"{username} is no longer a {role} of @{workspace}")
