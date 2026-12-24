import asyncio
import json
import logging
import os
import shutil
import time
import webbrowser
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import typer
import yaml
from dotenv import load_dotenv

from evalkit import version
from evalkit.cli import init_server
from evalkit.cli.admin_commands import register as register_admin
from evalkit.cli.client import ApiClient, ApiError
from evalkit.cli.local_run import (
    check_local,
    evaluate_local,
    local_input_schema,
    mark_interrupted,
    run_local,
)
from evalkit.cli.local_run import (
    credentials as local_credentials,
)
from evalkit.cli.runs_commands import register as register_runs
from evalkit.cli.server_extra import has_server_extra
from evalkit.cli.skill_targets import DEFAULT_TARGETS as DEFAULT_SKILL_TARGETS
from evalkit.cli.skill_targets import INSTALL_MANIFEST
from evalkit.cli.skill_targets import record as record_skill_target
from evalkit.cli.tokens_commands import register as register_tokens
from evalkit.cli.traces_commands import register as register_traces
from evalkit.cli.update import run_update
from evalkit.client import connection, links, oidc
from evalkit.client.agents import definition_of
from evalkit.client.api import ApiRequestError, VersionMismatch, encode
from evalkit.client.store import dropped_cases
from evalkit.client.summary import summary_lines
from evalkit.client.sync import (
    ResolvedPath,
    always_from_disk,
    git_revision,
    resolve_path,
    resolve_subfolder,
    sync_dataset,
)
from evalkit.config import DEFAULT_PORT, Config, LocalConfig, MissingEnvError, load_config
from evalkit.contracts.cases import REGISTRY_FILENAME, CaseEvaluators, is_case_yaml
from evalkit.contracts.enums import SyncSource
from evalkit.contracts.notes import API_TYPE_NOTE, JUDGE_MODEL_NOTE
from evalkit.contracts.settings import JudgeSettings, SimulatorSettings
from evalkit.core.agents import AgentDefinition, Driver, driver, explicit, server_may_drive
from evalkit.core.capabilities import sdk_capabilities
from evalkit.core.dataset_readme import README_FILENAME, parse_dataset_readme_file
from evalkit.core.fixtures import load_registries
from evalkit.core.harness import HarnessClient
from evalkit.core.importer import load_files
from evalkit.core.judge import configure_litellm
from evalkit.core.lint import fixture_findings
from evalkit.core.lint import lint as lint_cases
from evalkit.core.review import CaseState
from evalkit.core.runner import EVALUATION_CONCURRENCY, ScoringFailed
from evalkit.core.workspace import Reference, parse_reference, slug
from evalkit.credentials import MissingCredential
from evalkit.paths import contracts_root, docs_root, skills_root
from evalkit.store.base import GitRevision, Selection

# `serve` and `db upgrade` need the `evalkit-py[server]` extra; the base install
# is a thin HTTP client. The boundary is explicit here rather than hidden in
# per-command imports.
if has_server_extra():
    from evalkit.cli import server_commands
else:
    server_commands = None  # type: ignore[assignment]

RUN_POLL_SECONDS = 2.0
CASE_HINT = "evalkit review show <dataset> <case-id> shows one case and its link"

app = typer.Typer(
    name="evalkit",
    no_args_is_help=True,
    epilog="Bugs, feature requests and feedback: https://github.com/inferedge-ai/evalkit/issues",
)
datasets_app = typer.Typer(no_args_is_help=True, help="List datasets and their cases.")
harness_app = typer.Typer(no_args_is_help=True, help="Verify a client's Harness API.")
users_app = typer.Typer(no_args_is_help=True, help="Manage server users (admin only).")
skills_app = typer.Typer(no_args_is_help=True, help="Install the bundled agent skills.")
contracts_app = typer.Typer(no_args_is_help=True, help="Export the bundled API contracts.")
db_app = typer.Typer(no_args_is_help=True, help="Server database schema migrations (server only).")
review_app = typer.Typer(no_args_is_help=True, help="Request, give and read case reviews.")
experiments_app = typer.Typer(no_args_is_help=True, help="List experiments.")
app.add_typer(datasets_app, name="datasets")
app.add_typer(harness_app, name="harness")
app.add_typer(users_app, name="users")
app.add_typer(skills_app, name="skills")
app.add_typer(contracts_app, name="contracts")
app.add_typer(db_app, name="db")
app.add_typer(review_app, name="review")
app.add_typer(experiments_app, name="experiments")


def _print_version(value: bool) -> None:
    if value:
        typer.echo(version.current())
        raise typer.Exit()


@app.callback()
def main(
    show_version: bool = typer.Option(
        False, "--version", callback=_print_version, is_eager=True, help="Print the CLI version."
    ),
) -> None:
    """evalkit — self-hosted agent evals. Runs execute here against your local agent;
    results land on the server."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    configure_litellm()


def _active_connection() -> connection.Connection:
    try:
        return connection.active()
    except LookupError as exc:
        raise ApiError(str(exc)) from exc


def _client() -> ApiClient:
    active = _active_connection()
    try:
        auth = oidc.build_auth(active)
    except (LookupError, httpx2.HTTPError) as exc:
        raise ApiError(str(exc)) from exc
    return ApiClient(active.url, auth)


def _signed_in_connection() -> connection.Connection:
    active = _active_connection()
    try:
        connection.require_credentials(active)
    except LookupError as exc:
        raise ApiError(str(exc)) from exc
    return active


def _connection() -> connection.Connection:
    active = _signed_in_connection()
    me = _client().get("/api/auth/me").json()
    warning = connection.token_expiry_warning(active, me.get("token_expires_at"), datetime.now(UTC))
    if warning is not None:
        typer.secho(warning, fg="yellow", err=True)
    return active._replace(username=me["username"])


def _agent_slug(text: str) -> str:
    return slug(_parse(text, _connection().username or ""))


register_tokens(app, _client, lambda: _connection().username or "")
register_admin(app, _client, lambda: _connection().username or "")
register_traces(app, _client, _agent_slug)
register_runs(
    app,
    lambda: _client(),
    lambda text: _agent_definition(_parse(text, _connection().username or "")),
    lambda definition: HarnessClient(
        definition,
        local_credentials(_with_secrets(_local_config(), scoring=False), _connection()).key_for(
            "agent", definition.ref
        ),
    ),
)


def _parse(text: str, workspace: str) -> Reference:
    try:
        return parse_reference(text, workspace)
    except ValueError as exc:
        raise ApiError(str(exc)) from exc


def _comes_from_disk(ref: Reference) -> bool:
    listed = _client().get("/api/datasets", params={"workspace": ref.workspace}).json()
    last_sync = next((d["last_sync"] for d in listed if d["name"] == ref.name), None)
    return last_sync is None or last_sync["source"] != SyncSource.EXTENSION.value


def _resolve(
    arg: str,
    cases_root: Path,
    workspace: str,
    comes_from_disk: Callable[[Reference], bool] = always_from_disk,
):
    try:
        return resolve_path(arg, cases_root, workspace, comes_from_disk)
    except ValueError as exc:
        raise ApiError(str(exc)) from exc


def _local_config() -> LocalConfig:
    try:
        return LocalConfig.find_or_default([Path.cwd()])
    except ValueError as exc:
        raise ApiError(str(exc)) from exc


def _with_secrets(local: LocalConfig, *, scoring: bool) -> LocalConfig:
    try:
        return local.resolve_env(scoring=scoring)
    except MissingEnvError as exc:
        raise ApiError(str(exc)) from exc


def _server_config(path: Path) -> Config:
    load_dotenv(path.parent / ".env", override=False)
    try:
        return load_config(path)
    except ValueError as exc:
        raise ApiError(str(exc)) from exc


def _relative_files(
    path: Path, patterns: tuple[str, ...], *, allow_empty: bool = False
) -> list[tuple[str, Path]]:
    if path.is_dir():
        matched = sorted(
            f
            for pattern in patterns
            for f in path.rglob(pattern)
            if f.is_file() and not any(part.startswith(".") for part in f.relative_to(path).parts)
        )
        files = [(f.relative_to(path).as_posix(), f) for f in matched]
    else:
        files = [(path.name, path)]
    if not allow_empty and not any(name.endswith((".yaml", ".yml")) for name, _ in files):
        raise ApiError(f"no YAML files under {path}")
    return files


def _yaml_files(path: Path, *, allow_empty: bool = False) -> list[tuple[str, Path]]:
    files = _relative_files(path, ("*.yaml", "*.yml"), allow_empty=allow_empty)
    if path.is_dir():
        files = [(name, p) for name, p in files if is_case_yaml(p.relative_to(path))]
    return files


def _nearest_registry(path: Path) -> Path | None:
    start = path if path.is_dir() else path.parent
    for directory in (start, *start.parents):
        candidate = directory / REGISTRY_FILENAME
        if candidate.is_file():
            return candidate
    return None


def _print_findings(findings: list[dict]) -> None:
    for f in findings:
        marker = "✗" if f["severity"] == "error" else "⚠"
        typer.echo(f"  {marker} {f['code']} [{f['case_id']}] {f['message']}")


@app.command()
def login(
    url: str | None = typer.Option(
        None,
        "--url",
        help=f"Server base URL, for a server other than hosted evalkit "
        f"({connection.DEFAULT_SERVER_URL}), e.g. https://evalkit.internal",
    ),
    username: str = typer.Option(
        None,
        "--username",
        help="Password login; with SSO configured, admins only unless password_login is all, "
        "and refused when it is none.",
    ),
    password: str = typer.Option(None, "--password"),
    no_browser: bool = typer.Option(
        False,
        "--no-browser",
        help="Headless machine: show a code to enter on another device "
        "(device authorization grant).",
    ),
):
    """Log in to hosted evalkit, or to the server --url names, and store the login in
    ~/.evalkit/config.toml, replacing any earlier one.

    With single sign-on configured on the server, the command opens your browser at
    the identity provider and stores the IdP's tokens; they refresh themselves. Pass
    --username for a password login instead.
    Example: evalkit login · evalkit login --url https://evalkit.example.com
    """
    if url is None:
        url = connection.DEFAULT_SERVER_URL
        typer.echo(f"logging in to {url}; pass --url to log in to another server")
    providers_oidc = None
    if username is None:
        try:
            providers_oidc = oidc.fetch_providers(url)["oidc"]
        except (LookupError, httpx2.HTTPError) as exc:
            raise ApiError(str(exc)) from exc
    if providers_oidc is None:
        username = username or typer.prompt("Username")
        password = password or typer.prompt("Password", hide_input=True)
        body = (
            ApiClient(url)
            .post("/api/auth/login", json={"username": username, "password": password})
            .json()
        )
        path = connection.save(connection.Connection(url, body["token"], body["username"]))
        typer.echo(f"logged in as {username} on {url}; saved to {path}")
        return
    try:
        if no_browser:
            tokens = oidc.run_device_flow(providers_oidc, typer.echo)
        else:
            typer.echo("opening your browser to sign in; if it does not open, use the URL below")
            tokens = oidc.run_loopback_flow(providers_oidc, open_browser)
        if "refresh_token" not in tokens:
            raise ApiError(
                "the identity provider issued no refresh token; ask its admin to allow "
                "offline_access (refresh tokens) for this client"
            )
        me = oidc.register_identity(url, tokens)
    except (
        oidc.LoginTimedOut,
        oidc.NoDeviceGrant,
        oidc.LoginRefused,
        LookupError,
        httpx2.HTTPError,
    ) as exc:
        raise ApiError(str(exc)) from exc
    stored = oidc.login_from_tokens(url, providers_oidc, tokens)._replace(username=me["username"])
    path = connection.save(stored)
    typer.echo(f"logged in as {me['username']} on {url}; saved to {path}")


def open_browser(url: str) -> None:
    typer.echo(url)
    webbrowser.open(url)


@app.command()
def whoami():
    """Check the stored token: who it logs in as and when it expires.

    Exits 1 when the server rejects the token. Run it before a long run or
    before handing the token to an exporter. Example: evalkit whoami
    """
    active = _signed_in_connection()
    me = _client().get("/api/auth/me").json()
    source = " (from EVALKIT_SERVER_URL)" if active.from_env else ""
    typer.echo(f"{me['username']} on {active.url}{source}")
    if active.machine is not None:
        kind = "client credentials"
    elif active.oidc is not None:
        kind = "sso (refresh token stored; the access token renews itself)"
    else:
        kind = "password"
    typer.echo(f"login: {kind}")
    expires_at = me.get("token_expires_at")
    if expires_at is None:
        typer.echo("token does not expire")
    else:
        expires = datetime.fromisoformat(expires_at).astimezone(UTC)
        typer.echo(f"token expires {expires:%Y-%m-%d %H:%M} UTC")
    warning = connection.token_expiry_warning(active, expires_at, datetime.now(UTC))
    if warning is not None:
        typer.secho(warning, fg="yellow", err=True)


@app.command()
def update(
    server: str = typer.Option(
        None,
        "--server",
        help="Server base URL; defaults to the one you logged in to (or EVALKIT_SERVER_URL).",
    ),
    skills: bool = typer.Option(
        True,
        "--skills/--no-skills",
        help="After reinstalling, refresh the skills in every directory "
        "`evalkit skills install` wrote to.",
    ),
):
    """Reinstall the CLI from PyPI at the server's version.

    Run it from the project directory: it also moves an `evalkit-py==…` pin in
    ./pyproject.toml to the server's version and runs `uv sync`, so the CLI and the SDK
    match the server again after a deploy. After a reinstall it runs the new
    `evalkit skills install` again in every skills directory installed before, and in
    ./.agents/skills or ./.claude/skills if an earlier install put skills there. When
    either of those two holds an install, it refreshes both. A directory the install could
    not fully refresh does not stop the others: they are named at the end, with an error.

    Example: evalkit update · evalkit update --no-skills
    """
    server_url = server or _active_connection().url
    run_update(ApiClient(server_url, check_version=False), skills=skills)


@app.command()
def lint(
    path: Path = typer.Argument(..., help="Case YAML file or directory."),
    offline: bool = typer.Option(
        False,
        "--offline",
        help="Lint locally without a server: the no-server subset of the server lint. "
        "Skips the checks that need server state (registered custom evaluators, "
        "overlay targets).",
    ),
    dataset: str | None = typer.Option(
        None,
        "--dataset",
        help="Dataset these cases sync into. With it, the server also checks overlay "
        "targets against the other datasets in its workspace.",
    ),
    agent: str | None = typer.Option(
        None,
        "--agent",
        help="Agent to check case inputs against (its input_schema). Needs the server; "
        "on demand, not for CI.",
    ),
):
    """Lint case YAML without importing it (server-side by default).

    The server lint also checks fixture keys against the nearest fixtures.yaml,
    so it covers everything --offline does.

    Example: evalkit lint ./eval-cases --dataset client-cases · evalkit lint --offline datasets
    · evalkit lint ./eval-cases --agent support-triage
    """
    if offline and agent is not None:
        raise ApiError("--agent needs the server; drop --offline")
    if offline:
        if path.is_file() and not is_case_yaml(path):
            raise ApiError(f"{path} is not a case file; lint a case YAML file or a directory")
        sourced, sourced_overlays, schema_findings = load_files(
            [file_path for _, file_path in _yaml_files(path)],
            path if path.is_dir() else path.parent,
        )
        all_cases = [case for case, _ in sourced]
        all_overlays = [overlay for overlay, _ in sourced_overlays]
        known = {name for case in all_cases for name in case.evaluators.custom}
        known.update(name for ov in all_overlays for name in ov.evaluators.custom)
        findings = schema_findings + lint_cases(
            all_cases, all_overlays, known_custom_evaluators=known
        )
        registry = _nearest_registry(path)
        entries, registry_findings = load_registries([registry] if registry else [])
        findings.extend(registry_findings)
        registry_in_scope = registry is not None and registry.parent == path
        findings.extend(fixture_findings(all_cases, entries, warn_unused=registry_in_scope))
        if (path / README_FILENAME).is_file():
            findings.extend(parse_dataset_readme_file(path / README_FILENAME)[1])
        _print_findings([f.__dict__ for f in findings])
        errors = sum(1 for f in findings if f.severity == "error")
        warnings = sum(1 for f in findings if f.severity == "warning")
        typer.echo(f"{len(all_cases)} case(s): {errors} error(s), {warnings} warning(s)")
        if errors:
            raise typer.Exit(code=1)
        return
    conn = _connection()
    me = conn.username or ""
    params = {"dataset": slug(_parse(dataset, me))} if dataset else {}
    form: dict[str, str] = {}
    if agent:
        ref = _parse(agent, me)
        definition = _agent_definition(ref)
        _require_own_agent(definition, me, "lint against")
        if server_may_drive(definition):
            params["agent"] = slug(ref)
        elif definition.harness_url is None:
            form["input_schema"] = json.dumps(sdk_capabilities(definition).effective_input_schema)
        else:
            local = _with_secrets(_local_config(), scoring=False)
            try:
                schema = asyncio.run(local_input_schema(conn, local, ref))
            except (
                httpx2.HTTPError,
                ValueError,
                ApiRequestError,
                oidc.LoginExpired,
                oidc.ClientCredentialsRefused,
                LookupError,
            ) as exc:
                raise ApiError(f"harness {definition.ref}: {exc}") from exc
            form["input_schema"] = json.dumps(schema)
    files = _yaml_files(path)
    registry = _nearest_registry(path)
    if registry is not None:
        files.append((REGISTRY_FILENAME, registry))
        params["warn_unused_fixtures"] = str(registry.parent == path).lower()
    if (path / README_FILENAME).is_file():
        files.append((README_FILENAME, path / README_FILENAME))
    body = _client().post_files("/api/lint", files, params=params, data=form).json()
    _print_findings(body["findings"])
    typer.echo(f"{body['errors']} error(s), {body['warnings']} warning(s)")
    if body["errors"]:
        raise typer.Exit(code=1)


def _echo_removed_from(target: str, removed: list[str]) -> None:
    typer.echo(f"removed from {target}: " + ", ".join(removed))


def _sync_and_report(
    dataset_dir: Path,
    *,
    name: str,
    workspace: str,
    revision: GitRevision,
    subpath: str | None = None,
    fixtures_dir: Path | None = None,
    actor: str | None = None,
) -> None:
    try:
        report = sync_dataset(
            _client(),
            dataset_dir,
            name=name,
            workspace=workspace,
            revision=revision,
            subpath=subpath,
            fixtures_dir=fixtures_dir,
            actor=actor,
        )
    except ValueError as exc:
        raise ApiError(str(exc)) from exc
    _print_findings(report["findings"])
    if report["aborted"]:
        typer.secho("sync aborted on lint errors", fg="red")
        raise typer.Exit(code=1)
    typer.echo(
        f"synced {slug(Reference(name, workspace))}: created={report['created']} "
        f"patched={report['patched']} deleted={report['deleted']} "
        f"overlays_applied={report['overlays_applied']}"
        + (" readme=updated" if report.get("readme_changed") else "")
    )
    if report.get("removed"):
        typer.echo(
            f"removed {len(report['removed'])} case(s) no longer on disk: "
            + ", ".join(report["removed"])
        )
    if report.get("missing"):
        folder = resolve_subfolder(dataset_dir, subpath)
        whole = f"evalkit sync {name}" + (
            "" if workspace == _connection().username else f" --workspace {workspace}"
        )
        typer.echo(
            f"{len(report['missing'])} case(s) are no longer under {folder}/: "
            + ", ".join(report["missing"])
            + f". Sync the whole dataset ({whole}) to remove or move them."
        )
    if report.get("removed_from"):
        _echo_removed_from(report["removed_from"]["target"], report["removed_from"]["cases"])
    if report.get("promoted_to"):
        typer.echo(
            f"approved before, back in {report['promoted_to']['target']}: "
            + ", ".join(report["promoted_to"]["cases"])
        )
    for item in report.get("not_promoted") or []:
        typer.echo(f"approved before, not back in the target: {item['case']} ({item['reason']})")
    review = report.get("review") or {}
    if review.get("now_unreviewed"):
        typer.echo(
            f"{len(review['now_unreviewed'])} approved case(s) changed and are now unreviewed: "
            + ", ".join(review["now_unreviewed"])
        )
    if review.get("carried"):
        typer.echo(
            f"{len(review['carried'])} case(s) updated and back in review "
            "(no need to run `review request` again): "
            + ", ".join(f"{c['case_id']} ({c['reviewer']})" for c in review["carried"])
        )
    _echo_link(links.build_dataset_url(_server_url(), slug(Reference(name, workspace))))


@app.command()
def sync(
    path: str = typer.Argument(
        ..., help="Dataset name under the cases root, or a directory or case file on disk."
    ),
    workspace: str = typer.Option(
        None,
        "--workspace",
        help="Target workspace; defaults to yours. CI passes the shared one, e.g. dev.",
    ),
    version: str | None = typer.Option(
        None, "--version", help="Git sha label; detected from git when omitted."
    ),
    branch: str | None = typer.Option(None, "--branch", help="Detected from git when omitted."),
    dirty: bool | None = typer.Option(
        None, "--dirty/--no-dirty", help="Detected from git when omitted."
    ),
    actor: str | None = typer.Option(
        None, "--actor", help="Record this user as the author of the sync (admin only)."
    ),
):
    """Import a dataset into a workspace. The dataset is the directory under the cases
    root (`cases:` in evalkit.yaml, evalkit/cases by default), or the directory itself
    when it is outside the cases root; a whole dataset prunes cases no
    longer on disk, a subfolder or file patches just its cases. Uploads case YAML plus the
    nearest fixtures.yaml.

    Example: evalkit sync finance · evalkit sync finance/statement-analysis ·
    evalkit sync datasets/finance --workspace dev --version $GITHUB_SHA
    """
    conn = _connection()
    me = conn.username or ""
    target = workspace or me
    local = _local_config()
    resolved = _resolve(path, local.cases, me)
    if resolved.dataset_dir is None:
        raise ApiError(f"{path} is not on disk; sync needs a directory or file")
    detected = git_revision(resolved.dataset_dir)
    revision = GitRevision(
        sha=version if version is not None else detected.sha,
        branch=branch if branch is not None else detected.branch,
        dirty=dirty if dirty is not None else detected.dirty,
    )
    _sync_and_report(
        resolved.dataset_dir,
        name=resolved.ref.name,
        workspace=target,
        revision=revision,
        subpath=resolved.subpath,
        fixtures_dir=local.fixtures,
        actor=actor,
    )


@datasets_app.command("create")
def datasets_create(
    dataset: str = typer.Argument(..., help="finance (yours) or finance@prod."),
):
    """Create an empty suite dataset (writers of the workspace).

    A promotion target is fed by approvals in its source workspace, so its datasets
    start here. Example: evalkit datasets create finance@prod
    """
    ref = _parse(dataset, _connection().username or "")
    _client().post("/api/datasets", json={"name": ref.name, "workspace": ref.workspace})
    typer.echo(f"created {slug(ref)}")
    _echo_link(links.build_dataset_url(_server_url(), slug(ref)))


@datasets_app.command("list")
def datasets_list(
    dataset: str | None = typer.Argument(
        None, help="List this dataset's cases instead: finance (yours) or finance@dev."
    ),
    state: CaseState | None = typer.Option(
        None, "--state", help="Only cases in this review state (shared workspaces only)."
    ),
    tag: str | None = typer.Option(None, "--tag", help="Only cases carrying this tag."),
    workspace: str | None = typer.Option(
        None, "--workspace", help="Only datasets in this workspace, e.g. dev; defaults to all."
    ),
):
    """List datasets with kind and version, or one dataset's cases.

    With a dataset, prints each case's id, review state (shared workspaces only; `-`
    elsewhere), tags and fixture keys.

    Example: evalkit datasets list --workspace dev · evalkit datasets list finance@dev
    --state approved · evalkit datasets list finance --tag statement-analysis
    """
    if dataset is None:
        if state is not None or tag is not None:
            raise ApiError("--state and --tag filter a dataset's cases; pass a dataset")
        params = {"workspace": workspace.removeprefix("@")} if workspace is not None else {}
        found = _client().get("/api/datasets", params=params).json()
        for ds in found:
            last = ds.get("last_sync") or {}
            sha = (last.get("detail") or {}).get("sha") or "-"
            description = (ds.get("metadata") or {}).get("description")
            typer.echo(
                f"{ds['ref']:<32} kind={ds['kind']:<10} sha={sha[:12]}"
                + (f"  {description}" if description else "")
            )
        if found:
            typer.echo("evalkit datasets show <dataset> shows one dataset and its link")
        return
    if workspace is not None:
        raise ApiError("--workspace filters the dataset list; name the dataset as finance@dev")
    dataset_slug = slug(_parse(dataset, _connection().username or ""))
    params = {"tag": tag} if tag is not None else {}
    rows = _client().get(f"/api/datasets/{encode(dataset_slug)}/cases", params=params).json()
    if state is not None and rows and all(row["review"] is None for row in rows):
        raise ApiError(f"{dataset_slug} has no review state; only suites in shared workspaces do")
    shown = [row for row in rows if state is None or (row["review"] or {}).get("state") == state]
    for row in shown:
        review = row["review"] or {}
        fixtures = [f["key"] for f in row["files"]]
        typer.echo(
            f"{row['case_id']:<40} {review.get('state', '-'):<18} "
            f"tags={','.join(row['split_tags']) or '-'} "
            f"fixtures={','.join(fixtures) or '-'}"
        )
    typer.echo(f"{len(shown)} case(s) in {dataset_slug}")
    if shown:
        typer.echo(CASE_HINT)


@datasets_app.command("show")
def datasets_show(
    dataset: str = typer.Argument(..., help="finance (yours) or finance@dev."),
):
    """Show a dataset's kind, last sync, case count, review states and tags.

    Example: evalkit datasets show finance@dev
    """
    client = _client()
    ref = encode(slug(_parse(dataset, _connection().username or "")))
    ds = client.get(f"/api/datasets/{ref}").json()
    cases = client.get(f"/api/datasets/{ref}/cases").json()
    tags = client.get(f"/api/datasets/{ref}/tags").json()
    typer.echo(f"dataset: {ds['ref']}")
    typer.echo(f"kind: {ds['kind']}")
    last = ds.get("last_sync")
    if last is None:
        typer.echo("last sync: -")
    else:
        detail = last["detail"]
        typer.echo(
            f"last sync: {last['created_at']} by {last['actor']} ({last['source']}) "
            f"sha={(detail.get('sha') or '-')[:12]} branch={detail.get('branch') or '-'}"
            + (" dirty" if detail.get("dirty") else "")
        )
    typer.echo(f"cases: {len(cases)}")
    if any(case["review"] is not None for case in cases):
        states: dict[str, int] = {}
        for case in cases:
            state = (case["review"] or {}).get("state", "-")
            states[state] = states.get(state, 0) + 1
        typer.echo("review: " + (", ".join(f"{k} {v}" for k, v in sorted(states.items())) or "-"))
    typer.echo("tags: " + (", ".join(f"{t['name']} {t['count']}" for t in tags) or "-"))
    metadata = ds.get("metadata") or {}
    for key in sorted(metadata, key=_metadata_order):
        typer.echo(f"{key}: {_metadata_text(key, metadata[key])}")
    _echo_link(links.build_dataset_url(_server_url(), ds["ref"]))
    if ds.get("readme"):
        typer.echo("")
        typer.echo(ds["readme"].rstrip())


METADATA_KEYS = ("description", "attribution", "license", "links")


def _metadata_order(key: str) -> tuple[int, str]:
    return (METADATA_KEYS.index(key) if key in METADATA_KEYS else len(METADATA_KEYS), key)


def _metadata_text(key: str, value: object) -> str:
    if key == "license" and isinstance(value, dict):
        return " ".join(str(part) for part in (value.get("name"), value.get("url")) if part)
    if key == "links" and isinstance(value, list):
        return ", ".join(f"{link['label']} {link['url']}" for link in value)
    return str(value)


class _Progress:
    def __init__(self) -> None:
        self.exp_id: int | None = None

    def __call__(self, line: str) -> None:
        if line.startswith("experiment "):
            self.exp_id = int(line.split()[1])
        typer.echo(line)


def _warn_dropped(created: dict) -> None:
    for line in dropped_cases(created).lines():
        typer.secho(line, fg="yellow")


def _run_on_server(
    dataset_slug: str,
    agent_slug: str,
    selection: Selection,
    repetitions: int,
    model: str | None,
    resume: int | None,
    revision: GitRevision,
    judge: dict | None,
    evaluation_concurrency: int | None,
    simulator: SimulatorSettings | None = None,
) -> int:
    client = _client()
    if resume:
        scoring = {"evaluation_concurrency": evaluation_concurrency}
        exp_id = int(client.post(f"/api/experiments/{resume}/resume", json=scoring).json()["id"])
    else:
        payload = {
            "dataset": dataset_slug,
            "agent": agent_slug,
            "repetitions": repetitions,
            "selection": selection.model_dump(exclude_none=True),
            "model": model,
            "cases": revision.model_dump(exclude_none=True) or None,
            "evalkit_version": version.current(),
            "judge": judge,
            "simulator": simulator.model_dump(exclude_none=True) if simulator else None,
            "evaluation_concurrency": evaluation_concurrency,
        }
        created = client.post("/api/experiments", json=payload).json()
        exp_id = int(created["id"])
        _warn_dropped(created)
    typer.echo(f"experiment {exp_id}")
    _echo_experiment_link(exp_id)
    last = None
    while True:
        body = client.get(f"/api/experiments/{exp_id}").json()
        if body["status"] != last:
            typer.echo(f"  {body['status']} ({_progress_text(body['progress'])})")
            last = body["status"]
        if body["status"] in {"completed", "failed"}:
            break
        time.sleep(RUN_POLL_SECONDS)
    if body["status"] == "failed":
        typer.secho(f"experiment failed: {body.get('status_error')}", fg="red")
        raise typer.Exit(code=1)
    return exp_id


def _run_selection(
    resolved: ResolvedPath, tag: list[str] | None, case_id: list[str] | None
) -> Selection:
    if (tag or case_id) and resolved.subpath:
        raise ApiError(
            f"{resolved.subpath} already selects cases; drop it or drop --tag / --case-id"
        )
    if tag or case_id:
        return Selection.model_validate(_selection(tag, case_id))
    return resolved.selection


@app.command()
def run(
    dataset: str = typer.Argument(
        ...,
        help="finance · finance@dev · finance/<dir> · finance/<file>.yaml · a path",
    ),
    agent: str = typer.Option(
        ...,
        "--agent",
        help="myagent (yours, your laptop drives it) or ouragent@dev (the server drives it).",
    ),
    runs: int = typer.Option(1, "--runs", help="Repetitions per case."),
    tag: list[str] = typer.Option(
        None, "--tag", help="Run only cases carrying any of these tags. Repeatable."
    ),
    case_id: list[str] = typer.Option(None, "--case-id", help="Run only these case ids."),
    model: str = typer.Option(None, "--model", help="Model override (if the harness accepts it)."),
    resume: int = typer.Option(None, "--resume", help="Resume an experiment by id."),
    judge_model: str | None = typer.Option(
        None,
        "--judge-model",
        help=f"Judge model for this experiment; default: the server's. {JUDGE_MODEL_NOTE}",
    ),
    judge_provider: str | None = typer.Option(
        None,
        "--judge-provider",
        help="A registered LLM provider to judge with; judge-using evaluators run on the server.",
    ),
    judge_base_url: str | None = typer.Option(
        None,
        "--judge-base-url",
        help="Bring your own judge: judge-using evaluators run on this machine. Needs "
        "--judge-api-key-env.",
    ),
    judge_api_key_env: str | None = typer.Option(
        None,
        "--judge-api-key-env",
        help="The env var holding the key for --judge-base-url. Never stored.",
    ),
    judge_api_type: str | None = typer.Option(
        None,
        "--judge-api-type",
        help=f"With --judge-base-url, how to call it. Default: openai. {API_TYPE_NOTE}",
    ),
    judge_effort: str | None = typer.Option(None, "--judge-effort", help="Judge reasoning effort."),
    evaluation_concurrency: int | None = typer.Option(
        None,
        "--evaluation-concurrency",
        min=1,
        help=f"How many runs are scored at once. Default: {EVALUATION_CONCURRENCY} here, or "
        "the server's runner.evaluation_concurrency for a shared agent, which is also its limit.",
    ),
    simulator_model: str | None = typer.Option(
        None,
        "--simulator-model",
        help="The model that plays the simulated user, on the judge's endpoint. Default: the "
        "judge's model.",
    ),
    simulator_temperature: float | None = typer.Option(
        None,
        "--simulator-temperature",
        min=0,
        max=2,
        help="Sampling temperature of the simulated user. Default: the judge's.",
    ),
    simulator_seed: int | None = typer.Option(
        None,
        "--simulator-seed",
        min=0,
        help="Seed for the simulated user's model, for models that take one.",
    ),
):
    """Run an experiment. Your own agent runs from this machine; results land on the server.

    Runs every selected case, whatever its review state. Checks every selected
    case's input against the agent's input_schema (or, when it declares none,
    the default: a required string `question`) and refuses the whole experiment
    if any case fails, listing each one. `evalkit lint <dir> --agent <name>`
    shows the same errors before you sync.

    Example: evalkit run finance --agent research-agent ·
    evalkit run finance@dev --tag statement-analysis --tag ratios --agent ouragent@dev
    """
    conn = _connection()
    me = conn.username or ""
    agent_ref = _parse(agent, me)
    definition = _agent_definition(agent_ref)
    route = driver(definition)
    if route is Driver.SDK:
        raise ApiError(
            f"{definition.ref} is a code-driven agent (no harness_url); "
            "run it with evalkit.sdk.run_experiment, or if it serves the Harness API, "
            f"set its URL: evalkit agents edit {definition.ref} --harness-url URL"
        )
    if route is Driver.CLI and definition.workspace != me:
        raise ApiError(
            f"{definition.ref} belongs to {definition.workspace}'s workspace; "
            "only its owner can run it"
        )
    local = _local_config()
    if route is Driver.CLI:
        local = _with_secrets(local, scoring=True)
        _require_agent_key(local, conn, definition)
    resolved = _resolve(dataset, local.cases, me, _comes_from_disk)
    selection = _run_selection(resolved, tag, case_id)
    revision = git_revision(resolved.dataset_dir) if resolved.dataset_dir else GitRevision()
    if resolved.dataset_dir is not None and resume is None:
        _sync_and_report(
            resolved.dataset_dir,
            name=resolved.ref.name,
            workspace=me,
            revision=revision,
            fixtures_dir=local.fixtures,
        )
    dataset_slug = slug(resolved.ref)
    judge = _judge_override(
        judge_model, judge_provider, judge_base_url, judge_api_type, judge_effort
    )
    judge_key = _judge_api_key(judge, judge_api_key_env, resuming=resume is not None)
    simulator = _simulator_override(
        simulator_model, simulator_temperature, simulator_seed, resuming=resume is not None
    )
    if route is Driver.SERVER:
        exp_id = _run_on_server(
            dataset_slug,
            slug(agent_ref),
            selection,
            runs,
            model,
            resume,
            revision,
            judge,
            evaluation_concurrency,
            simulator,
        )
    else:
        progress = _Progress()
        try:
            exp_id = asyncio.run(
                run_local(
                    conn,
                    local,
                    agent=agent_ref,
                    dataset_slug=dataset_slug,
                    selection=selection,
                    repetitions=runs,
                    model=model,
                    resume=resume,
                    revision=revision,
                    progress=progress,
                    judge=JudgeSettings.model_validate(judge) if judge else None,
                    judge_api_key=judge_key,
                    simulator=simulator,
                    evaluation_concurrency=evaluation_concurrency or EVALUATION_CONCURRENCY,
                )
            )
        except KeyboardInterrupt:
            if progress.exp_id is not None:
                asyncio.run(mark_interrupted(conn, progress.exp_id, me))
            typer.secho("interrupted", fg="red")
            raise typer.Exit(code=130) from None
        except ScoringFailed as exc:
            raise ApiError(f"{exc}\nfinish it with: evalkit evaluate {exc.exp_id}") from exc
        except (
            VersionMismatch,
            ApiRequestError,
            oidc.LoginExpired,
            oidc.ClientCredentialsRefused,
            ValueError,
            KeyError,
            LookupError,
        ) as exc:
            raise ApiError(str(exc)) from exc
    _render_summary(_client().get(f"/api/experiments/{exp_id}/scorecard").json())
    _echo_experiment_link(exp_id)


def _judge_api_key(judge: dict | None, env_name: str | None, *, resuming: bool) -> str | None:
    own = judge is not None and judge.get("base_url") is not None
    if env_name is None:
        if own:
            raise ApiError("--judge-base-url needs --judge-api-key-env NAME, the key's env var")
        return None
    if not own and not resuming:
        raise ApiError("--judge-api-key-env goes with --judge-base-url or --resume")
    return _env_value(env_name)


def _env_value(name: str) -> str:
    if name not in os.environ:
        raise ApiError(f"env var {name} is not set")
    return os.environ[name]


ENDPOINT_JUDGE_SETTINGS = (
    "provider",
    "base_url",
    "api_type",
    "reasoning_effort",
    "max_tokens",
    "params",
)


def _simulator_override(
    model: str | None, temperature: float | None, seed: int | None, *, resuming: bool
) -> SimulatorSettings | None:
    if model is None and temperature is None and seed is None:
        return None
    if resuming:
        raise ApiError(
            "--simulator-* flags set up a new experiment; a resumed one keeps its simulator"
        )
    if model == "":
        raise ApiError("--simulator-model needs a model name")
    return SimulatorSettings(model=model, temperature=temperature, seed=seed)


def _judge_override(
    model: str | None,
    provider: str | None,
    base_url: str | None,
    api_type: str | None,
    effort: str | None,
) -> dict | None:
    if provider is not None and base_url is not None:
        raise ApiError("pass --judge-provider or --judge-base-url, not both")
    if api_type is not None and base_url is None:
        raise ApiError("--judge-api-type goes with --judge-base-url")
    changes = {
        key: value
        for key, value in {
            "model": model,
            "provider": provider,
            "base_url": base_url,
            "api_type": api_type,
            "reasoning_effort": effort,
        }.items()
        if value is not None
    }
    if not changes:
        return None
    found = _client().get_if_found("/api/judge-default")
    current = found.json() if found is not None else {}
    if provider is not None or base_url is not None:
        current = {k: v for k, v in current.items() if k not in ENDPOINT_JUDGE_SETTINGS}
    return {**current, **changes}


def _require_agent_key(
    local: LocalConfig, conn: connection.Connection, agent: AgentDefinition
) -> None:
    try:
        local_credentials(local, conn).key_for("agent", agent.ref)
    except MissingCredential as exc:
        raise ApiError(str(exc)) from exc


def _agent_definition(ref: Reference) -> AgentDefinition:
    return definition_of(_client().get(f"/api/agents/{encode(explicit(ref))}").json())


@app.command()
def evaluate(
    experiment_id: int,
    refetch_trajectories: bool = typer.Option(
        False,
        "--refetch-trajectories",
        help="Poll the collector again for runs whose trajectory was partial or unavailable, "
        "then re-score them.",
    ),
    evaluation_concurrency: int | None = typer.Option(
        None,
        "--evaluation-concurrency",
        min=1,
        help=f"How many runs are scored at once (default {EVALUATION_CONCURRENCY}).",
    ),
    judge_api_key_env: str | None = typer.Option(
        None,
        "--judge-api-key-env",
        help="For an experiment that brought its own judge (--judge-base-url): the env var "
        "holding its key. Keys are never stored, so re-scoring asks again.",
    ),
):
    """Re-score an experiment's recorded runs from this machine (idempotent).

    Scores already recorded are kept; evaluators that errored run again.

    Refuses experiments that used Python evaluators; re-score those with
    evalkit.sdk.evaluate_experiment from the script that defines them.

    Example: evalkit evaluate <experiment-id> --refetch-trajectories
    """
    local = _with_secrets(_local_config(), scoring=True)
    conn = _connection()
    body = _client().get(f"/api/experiments/{experiment_id}").json()
    python_evaluators = body["config"]["snapshot"].get("code_evaluators") or []
    if python_evaluators:
        raise ApiError(
            f"experiment {experiment_id} used python evaluators "
            f"{', '.join(python_evaluators)}; re-score it with evalkit.sdk.evaluate_experiment "
            "from the script that defines them"
        )
    try:
        asyncio.run(
            evaluate_local(
                conn,
                local,
                experiment_id,
                progress=typer.echo,
                refetch_trajectories=refetch_trajectories,
                evaluation_concurrency=evaluation_concurrency or EVALUATION_CONCURRENCY,
                judge_api_key=_env_value(judge_api_key_env) if judge_api_key_env else None,
            )
        )
    except ScoringFailed as exc:
        raise ApiError(f"{exc}\nfinish it with: evalkit evaluate {experiment_id}") from exc
    except (
        VersionMismatch,
        ApiRequestError,
        oidc.LoginExpired,
        oidc.ClientCredentialsRefused,
        ValueError,
        KeyError,
        LookupError,
    ) as exc:
        raise ApiError(str(exc)) from exc
    typer.echo(f"evaluated {experiment_id}")
    _echo_experiment_link(experiment_id)


def _progress_text(progress: dict) -> str:
    total = progress["total"]
    parts = [f"{progress['ran']}/{total} ran", f"{progress['evaluated']}/{total} evaluated"]
    if progress.get("errored"):
        parts.append(f"{progress['errored']} errored")
    if progress.get("partly_errored"):
        parts.append(f"{progress['partly_errored']} partly errored")
    if invalid := progress.get("invalid_runs"):
        parts.append(f"{invalid} {'run' if invalid == 1 else 'runs'} invalid")
    return ", ".join(parts)


def _describe_errored(progress: dict) -> str:
    parts = []
    if progress.get("errored"):
        parts.append(f"{progress['errored']} of {progress['total']} cases errored")
    if progress.get("partly_errored"):
        parts.append(f"{progress['partly_errored']} of {progress['total']} cases partly errored")
    if invalid := progress.get("invalid_runs"):
        parts.append(f"{invalid} {'run' if invalid == 1 else 'runs'} invalid")
    return ", ".join(parts)


def _server_url() -> str:
    return _active_connection().url


def _echo_link(url: str) -> None:
    typer.echo(f"link: {url}")


def _echo_experiment_link(exp_id: int) -> None:
    _echo_link(links.build_experiment_url(_server_url(), exp_id))


def _lease_text(body: dict) -> str:
    if body["status"] not in {"running", "evaluating"} or not body.get("lease_holder"):
        return ""
    expires = datetime.fromisoformat(body["lease_expires_at"])
    left = int((expires - datetime.now(UTC)).total_seconds())
    if left < 0:
        return f"\n  held by {body['lease_holder']} (lease expired {-left}s ago; runner stopped?)"
    return f"\n  held by {body['lease_holder']} (lease expires in {left}s)"


@app.command()
def status(experiment_id: int):
    """Show one experiment: dataset, agent, status, progress, link, and who holds it.

    `evalkit summary <id>` shows its scorecard.

    Example: evalkit status 42
    """
    body = _client().get(f"/api/experiments/{experiment_id}").json()
    typer.echo(
        f"experiment {body['id']}  #{body['number']} of {body['dataset']}  agent={body['agent']}\n"
        f"  status={body['status']} {_progress_text(body['progress'])}{_lease_text(body)}"
    )
    if body.get("status_error"):
        typer.secho(f"  error: {body['status_error']}", fg="red")
    typer.echo(f"  link: {links.build_experiment_url(_server_url(), body['id'])}")


def _render_summary(report: dict, base: dict | None = None) -> None:
    for line in summary_lines(report, base):
        typer.echo(line)


@app.command()
def summary(
    experiment_id: int,
    baseline: int = typer.Option(None, "--baseline", help="Baseline experiment id for deltas."),
):
    """Render an experiment's scorecard as a console table, then its link.

    Example: evalkit summary <experiment-id> --baseline <older-id>
    """
    if baseline is None:
        _render_summary(_client().get(f"/api/experiments/{experiment_id}/scorecard").json())
    else:
        reports = (
            _client()
            .get("/api/experiments/compare", params={"base": baseline, "compare": experiment_id})
            .json()
        )
        _render_summary(reports["compare"], reports["base"])
    _echo_experiment_link(experiment_id)


@experiments_app.command("list")
def experiments_list(
    agent: str | None = typer.Option(None, "--agent", help="myagent (yours) or myagent@dev."),
    dataset: str | None = typer.Option(None, "--dataset", help="finance (yours) or finance@dev."),
    limit: int = typer.Option(20, "--limit", help="How many, newest first."),
):
    """List experiments, newest first, with their bucket scores.

    `evalkit status <id>` shows one of them with its link.

    Example: evalkit experiments list --dataset finance@dev
    """
    me = _connection().username or ""
    params: dict = {"limit": limit}
    if agent is not None:
        params["agent"] = slug(_parse(agent, me))
    if dataset is not None:
        params["dataset"] = slug(_parse(dataset, me))
    found = _client().get("/api/experiments", params=params).json()
    if not found:
        typer.echo("no experiments")
        return
    typer.echo(
        f"{'id':>5}  {'dataset':<28} {'agent':<24} {'status':<10} {'started':<16}  bucket scores"
    )
    for exp in found:
        scores = " ".join(f"{bucket} {_fmt_score(v)}" for bucket, v in exp["scores"].items())
        if errored := _describe_errored(exp["progress"]):
            scores = f"{errored}  {scores}".rstrip()
        typer.echo(
            f"{exp['id']:>5}  {exp['dataset']:<28} {exp['agent']:<24} {exp['status']:<10} "
            f"{exp['started_at'][:16].replace('T', ' ')}  {scores or '-'}"
        )
    typer.echo("evalkit status <id> shows one experiment and its link")


def _fmt_score(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _require_own_agent(definition: AgentDefinition, me: str, action: str) -> None:
    if not definition.workspace_is_shared and definition.workspace != me:
        raise ApiError(
            f"{definition.ref} belongs to {definition.workspace}'s workspace; "
            f"only its owner can {action} it"
        )


@harness_app.command("check")
def harness_check(
    agent: str = typer.Argument(
        ..., help="myagent (yours, your laptop drives it) or ouragent@dev (the server drives it)."
    ),
):
    """Exercise a harness's Harness API and print a per-capability table.

    Example: evalkit harness check myagent · evalkit harness check ouragent@dev
    """
    conn = _connection()
    ref = _parse(agent, conn.username or "")
    definition = _agent_definition(ref)
    _require_own_agent(definition, conn.username or "", "check")
    if definition.archived:
        raise ApiError(f"agent {definition.ref} is archived")
    if driver(definition) is Driver.SDK:
        raise ApiError(
            f"{definition.ref} is a code-driven agent (no harness_url); "
            "use evalkit traces check AGENT SESSION_ID"
        )
    if server_may_drive(definition):
        checks = _client().post(f"/api/agents/{encode(slug(ref))}/check").json()["checks"]
    else:
        local = _with_secrets(_local_config(), scoring=False)
        try:
            checks = asyncio.run(check_local(conn, local, ref))
        except (
            ValueError,
            KeyError,
            ApiRequestError,
            oidc.LoginExpired,
            oidc.ClientCredentialsRefused,
            LookupError,
        ) as exc:
            raise ApiError(str(exc)) from exc
    failed = False
    for capability, entry in checks.items():
        marker = {"pass": "✓", "warn": "!", "fail": "✗", "skipped": "-"}[entry["status"]]
        typer.echo(f"  {marker} {capability:<14} {entry['detail']}")
        failed = failed or entry["status"] == "fail"
    if failed:
        raise typer.Exit(code=1)


@users_app.command("add")
def users_add(
    username: str,
    password: str = typer.Option(
        None, "--password", hide_input=True, help="Prompted for when --subject is not given."
    ),
    subject: str = typer.Option(
        None,
        "--subject",
        help="Bind the new user to this identity provider subject: a machine user, no password.",
    ),
):
    """Create a user (admin only).

    With --subject the user is a machine user bound to that subject at the identity
    provider: no password, no browser login. Without it, a password user; with SSO
    configured and password_login admin, that user can only sign in once made admin;
    with password_login none the server refuses it, so add machine users with --subject.

    Examples: evalkit users add alice · evalkit users add ci-bot --subject 0oa...
    """
    if subject is not None:
        resp = _client().post("/api/users", json={"username": username, "subject": subject})
    else:
        password = password or typer.prompt("Password", hide_input=True)
        resp = _client().post("/api/users", json={"username": username, "password": password})
    typer.echo(f"created {resp.json()['username']}")


@users_app.command("bind")
def users_bind(username: str, subject: str = typer.Option(..., "--subject")):
    """Bind an existing user to an identity provider subject (admin only).

    Resolves a 409 at sign-in, links a password account that predates SSO, or binds
    a machine client to an existing user. Example: evalkit users bind alice --subject 0oa...
    """
    _client().post(f"/api/users/{username}/identity", json={"subject": subject})
    typer.echo(f"bound {username} to subject {subject}")


@users_app.command("archive")
def users_archive(username: str):
    """Archive a user: revoke their login tokens, block login, archive their workspace.

    Agent tokens they minted keep working: they belong to the agent.

    Users are never deleted, so their experiments keep an owner and the name
    stays reserved. Admin only. Example: evalkit users archive alice
    """
    _client().post(f"/api/users/{username}/archive")
    typer.echo(f"archived {username}")


@users_app.command("restore")
def users_restore(username: str):
    """Let an archived user log in again (admin only). Example: evalkit users restore alice

    Their personal workspace is restored too when it was archived with them.
    """
    _client().post(f"/api/users/{username}/restore")
    typer.echo(f"restored {username}")


@users_app.command("set-password")
def users_set_password(
    username: str,
    password: str = typer.Option(..., prompt=True, hide_input=True, confirmation_prompt=True),
):
    """Set a user's password and sign them out everywhere (admin only).

    Example: evalkit users set-password alice
    """
    _client().post(f"/api/users/{username}/password", json={"password": password})
    typer.echo(f"password set for {username}")


@users_app.command("promote")
def users_promote(username: str):
    """Make a user an admin (admin only). Example: evalkit users promote alice

    With auth.oidc.admin_claim set, the server refuses this for people bound to the
    identity provider: its claim decides who is an admin.
    """
    _client().post(f"/api/users/{username}/promote")
    typer.echo(f"{username} is an admin")


@users_app.command("demote")
def users_demote(username: str):
    """Remove a user's admin flag; the last admin stays. Example: evalkit users demote alice

    With auth.oidc.admin_claim set, a person who signs in through the identity provider
    is an admin again at their next sign-in if the claim still names them.
    """
    _client().post(f"/api/users/{username}/demote")
    typer.echo(f"{username} is no longer an admin")


@users_app.command("list")
def users_list():
    """List users (admin only). Example: evalkit users list"""
    for user in _client().get("/api/users").json():
        flags = " ".join(
            flag
            for flag, on in (
                ("ADMIN", user["is_admin"]),
                ("ARCHIVED", user["archived"]),
                ("SUBJECT", user["has_subject"]),
            )
            if on
        )
        email = user["email"] or ""
        typer.echo(
            f"{user['username']:<24} {user['kind']:<8} {email:<32} {flags:<22} "
            f"created {user['created_at']}"
        )


DOCS_DIR = "evalkit-docs"
INSTALL_LEAVES_OUT = shutil.ignore_patterns(".env", "*.whl", "__pycache__", "*.pyc")
DOCS_LEAVE_OUT = shutil.ignore_patterns(".env", "*.whl", "__pycache__", "*.pyc", "images")


def describe_installed(names: list[str]) -> str:
    skills = [name for name in names if name != DOCS_DIR]
    parts = [f"{len(skills)} skill{'' if len(skills) == 1 else 's'}"] if skills else []
    return " and ".join([*parts, f"{DOCS_DIR}/"] if DOCS_DIR in names else parts)


def install_skills_into(target: Path, sources: dict[str, Path]) -> list[Path]:
    target.mkdir(parents=True, exist_ok=True)
    manifest = target / INSTALL_MANIFEST
    previous = manifest.read_text().split() if manifest.is_file() else []
    for name in previous:
        if name not in sources and (target / name).is_dir():
            shutil.rmtree(target / name)
            typer.echo(f"{target}: removed {name}, which an earlier install put there")
    updated: list[str] = []
    written: list[str] = []
    skipped: list[str] = []
    for name, source in sources.items():
        destination = target / name
        if destination.exists() and name not in previous:
            skipped.append(name)
            continue
        if destination.exists():
            shutil.rmtree(destination)
            updated.append(name)
        else:
            written.append(name)
        ignore = DOCS_LEAVE_OUT if name == DOCS_DIR else INSTALL_LEAVES_OUT
        shutil.copytree(source, destination, ignore=ignore)
    manifest.write_text("".join(f"{name}\n" for name in [*updated, *written]))
    record_skill_target(target)
    done = [
        f"{verb} {describe_installed(names)}"
        for verb, names in (("updated", updated), ("wrote", written))
        if names
    ]
    typer.echo(f"{target}: {', '.join(done) or 'wrote nothing'}")
    for name in skipped:
        typer.echo(
            f"{target}: skipped {name}: {target / name} is already there "
            "and no evalkit install put it there"
        )
    return [target / name for name in skipped]


@skills_app.command("install")
def skills_install(
    target: Path = typer.Option(
        None,
        "--target",
        help="Install into this one directory instead of .agents/skills/ and .claude/skills/",
    ),
):
    """Copy the bundled skills, and the user docs they link to, into this repo's
    .agents/skills/ and .claude/skills/ directories.

    The docs go to evalkit-docs/ beside the skills. A directory an earlier install put there
    that this version no longer ships is removed. A directory with the name of an evalkit skill
    (or evalkit-docs) that no evalkit install put there is never overwritten: the command skips
    it, installs the rest and exits with an error.
    `evalkit update` refreshes every directory installed this way.

    Example: evalkit skills install
    """
    root = skills_root()
    skills = sorted(p for p in root.iterdir() if (p / "SKILL.md").is_file())
    if not skills:
        raise ApiError(f"no skills found under {root}")
    sources = {skill.name: skill for skill in skills} | {DOCS_DIR: docs_root()}
    skipped = [
        path
        for directory in ([target] if target is not None else DEFAULT_SKILL_TARGETS)
        for path in install_skills_into(directory, sources)
    ]
    if skipped:
        raise ApiError(
            f"did not overwrite {', '.join(str(path) for path in skipped)}. "
            "Rename what is yours, remove what is an old copy of evalkit's skills, then run "
            "`evalkit skills install` again; or pass --target DIR to install elsewhere."
        )


@contracts_app.command("export")
def contracts_export(
    target: Path = typer.Option(
        Path("contracts"), "--target", help="Directory to write the contract files into."
    ),
):
    """Write the bundled API contracts (OpenAPI + accepted ATIF versions) to a directory.

    Exports harness-api-v1.json, custom-evaluator-api-v1.json, atif-accepted.json,
    span-mapping-v1.json and cases-v1.json (the case YAML schema), matching the
    installed evalkit version.

    Example: evalkit contracts export --target ./contracts
    """
    root = contracts_root()
    files = sorted(p for p in root.iterdir() if p.suffix == ".json")
    if not files:
        raise ApiError(f"no contract files found under {root}")
    target.mkdir(parents=True, exist_ok=True)
    for file in files:
        shutil.copyfile(file, target / file.name)
        typer.echo(f"exported {file.name} → {target / file.name}")


@app.command("init-server")
def init_server_command(
    directory: Path = typer.Option(
        init_server.DEFAULT_DIR, "--dir", help="Directory for the try kit, config.yaml and .env."
    ),
    database_url: str | None = typer.Option(
        None,
        "--database-url",
        envvar="EVALKIT_DATABASE_URL",
        help="Postgres URL; the database is created when missing.",
    ),
    llm_base_url: str | None = typer.Option(
        None,
        "--llm-base-url",
        envvar="LLM_BASE_URL",
        help="OpenAI-compatible endpoint for the judge and the sample agent.",
    ),
    llm_model: str | None = typer.Option(
        None, "--llm-model", envvar="LLM_MODEL", help="Model name at that endpoint."
    ),
    llm_api_key: str | None = typer.Option(
        None, "--llm-api-key", envvar="LLM_API_KEY", help="API key for that endpoint."
    ),
    admin_password: str | None = typer.Option(
        None,
        "--admin-password",
        envvar="EVALKIT_ADMIN_PASSWORD",
        help="Password of the `admin` user you log in as.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Never prompt; use flags, env, defaults."),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing kit in --dir: config.yaml, .env and the kit's files, "
        "including your edits to its cases and scripts.",
    ),
    kit_only: bool = typer.Option(
        False, "--kit-only", help="Only copy the try kit; no database, config.yaml or .env."
    ),
    port: int = typer.Option(
        DEFAULT_PORT,
        "--port",
        min=1,
        max=65535,
        help="Port to serve on; written into server.base_url, which `evalkit serve` reads. "
        "With --kit-only, set EVALKIT_PORT in the kit's .env instead.",
    ),
):
    """Set up an evalkit server on this machine, against a Postgres you already run.

    Copies the try kit (sample agent, cases, run.py) into --dir.

    Creates the database when missing and migrates it.

    Writes config.yaml (blobs under <dir>/data) and .env (your LLM, the admin password).

    Each value comes from its flag or env var; anything missing is prompted for.

    Example: evalkit init-server --port 9500 · evalkit init-server --kit-only --dir ./evalkit-try
    """
    existing = init_server.kit_files_in(directory)
    if existing and not force:
        raise ApiError(
            f"{directory} already holds a try kit ({', '.join(existing)}); "
            "pass --force to overwrite it, edits included"
        )
    if kit_only:
        init_server.copy_kit(directory, docker=True)
        typer.echo(f"copied the try kit to {directory}")
        if port != DEFAULT_PORT:
            typer.echo(f"copy .env.example to .env and set EVALKIT_PORT={port} to serve on {port}")
        return
    if server_commands is None:
        raise ApiError(
            "`evalkit init-server` needs the server extra — pip install 'evalkit-py[server]'"
        )
    flags = {
        "database_url": database_url,
        "llm_base_url": llm_base_url,
        "llm_model": llm_model,
        "llm_api_key": llm_api_key,
        "admin_password": admin_password,
    }
    answers = init_server.resolve(flags, yes=yes)
    typer.echo(init_server.DATABASE_NOTICE)
    created = server_commands.init_database(answers.database_url)
    typer.echo(
        "created the database and migrated it"
        if created
        else "the database already existed; migrated it"
    )
    saved_key = init_server.existing_encryption_key(directory)
    new_key = saved_key or server_commands.new_encryption_key()
    encryption_key: str | None = new_key
    if created or not server_commands.has_llm_setup(answers.database_url):
        server_commands.register_default_judge(
            answers.database_url,
            new_key,
            answers.llm_base_url,
            answers.llm_api_key,
            answers.llm_model,
        )
        typer.echo(f"registered {answers.llm_base_url} as the default judge ({answers.llm_model})")
    else:
        typer.secho(
            "the database already has LLM providers or a default judge; left them as they are. "
            "Change them with `evalkit llm-providers` and `evalkit judge-default set`. A server "
            "using this database needs the encryption_key it was set up with.",
            fg="yellow",
        )
        if saved_key is None:
            encryption_key = None
            typer.secho(
                f"set EVALKIT_ENCRYPTION_KEY in {directory / '.env'} to that key before "
                "`evalkit serve`; the line is there, commented out.",
                fg="yellow",
            )
    init_server.copy_kit(directory, docker=False)
    init_server.write_server_files(directory, answers, encryption_key, port)
    typer.echo(f"set up {directory}: config.yaml, .env and the try kit")
    typer.echo("next, start the server:")
    typer.echo(f"  cd {directory} && evalkit serve")
    typer.echo("then, in another terminal from the same folder, log in:")
    typer.echo(f"  evalkit login --url {init_server.local_url(port)} --username admin")
    typer.echo("  (this replaces a login you saved; Try it locally step 1 shows how to keep it)")
    typer.echo("and follow Try it locally from step 2 (the CLI is already installed)")


@app.command()
def serve(
    config: Path = typer.Option(Path("config.yaml"), "--config", help="Path to config.yaml."),
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int | None = typer.Option(
        None,
        "--port",
        min=1,
        max=65535,
        help="Default: the port in server.base_url, else 8020.",
    ),
):
    """Start the evalkit server (API + UI).

    Example: evalkit serve --config /etc/evalkit/config.yaml --port 9500
    """
    if server_commands is None:
        raise ApiError("`evalkit serve` needs the server extra — pip install 'evalkit-py[server]'")
    cfg = _server_config(config)
    server_commands.serve(cfg, host, port or cfg.server.port)


@app.command()
def worker(
    config: Path = typer.Option(Path("config.yaml"), "--config", help="Path to config.yaml."),
):
    """Run the evalkit job worker as its own process: it stores agents' app runs on
    their schedules. Set worker.embedded: false in the server's config so that
    `evalkit serve` runs no worker of its own. It needs the same config and
    environment as the server, and the schema `evalkit db upgrade` applies.

    Example: evalkit worker --config /etc/evalkit/config.yaml
    """
    if server_commands is None:
        raise ApiError("`evalkit worker` needs the server extra — pip install 'evalkit-py[server]'")
    server_commands.worker(_server_config(config))


@db_app.command("upgrade")
def db_upgrade(
    config: Path = typer.Option(Path("config.yaml"), "--config", help="Path to config.yaml."),
    revision: str = typer.Option("head", "--revision", help="Stop at this revision, e.g. 0006."),
):
    """Run schema migrations against the configured database.

    Example: evalkit db upgrade --config /etc/evalkit/config.yaml --revision 0006
    """
    if server_commands is None:
        raise ApiError(
            "`evalkit db upgrade` needs the server extra — pip install 'evalkit-py[server]'"
        )
    server_commands.db_upgrade(_server_config(config), revision)
    typer.echo(f"migrations applied up to {revision}")


@db_app.command("downgrade")
def db_downgrade(
    config: Path = typer.Option(Path("config.yaml"), "--config", help="Path to config.yaml."),
    revision: str = typer.Option(
        ...,
        "--revision",
        help="Go back to this revision, e.g. 0025, or <branch>@base to remove a package's branch.",
    ),
):
    """Undo schema migrations down to a revision. Drops the tables and columns the
    undone migrations added, with their data: back up the database first.

    Example: evalkit db downgrade --config /etc/evalkit/config.yaml --revision billing@base
    """
    if server_commands is None:
        raise ApiError(
            "`evalkit db downgrade` needs the server extra — pip install 'evalkit-py[server]'"
        )
    server_commands.db_downgrade(_server_config(config), revision)
    typer.echo(f"migrations undone down to {revision}")


@db_app.command("rekey")
def db_rekey(
    config: Path = typer.Option(Path("config.yaml"), "--config", help="Path to config.yaml."),
    old_key_env: str = typer.Option(..., "--old-key-env", help="Env var with the old key."),
    new_key_env: str = typer.Option(..., "--new-key-env", help="Env var with the new key."),
):
    """Re-encrypt every stored API key (agents, remote evaluators, LLM providers, trace
    sources) after an encryption_key change (server-side).

    Example: evalkit db rekey --config config.yaml --old-key-env OLD --new-key-env NEW
    """
    if server_commands is None:
        raise ApiError("`db rekey` needs the server extra — pip install 'evalkit-py[server]'")
    missing = [name for name in (old_key_env, new_key_env) if name not in os.environ]
    if missing:
        raise ApiError(f"set {', '.join(missing)} first")
    count = asyncio.run(
        server_commands.rekey(
            _server_config(config), os.environ[old_key_env], os.environ[new_key_env]
        )
    )
    typer.echo(f"re-encrypted {count} stored API key(s)")


if __name__ == "__main__":
    app()


def _selection(tag: list[str] | None, case_id: list[str] | None) -> dict:
    if tag and case_id:
        raise ApiError("pass --tag or --case-id, not both")
    if case_id:
        return {"case_ids": list(case_id)}
    if tag:
        return {"tags": list(tag)}
    return {"all": True}


def _dataset_ref(dataset: str) -> str:
    return encode(slug(_parse(dataset, _connection().username or "")))


def _case_path(dataset: str, case_id: str) -> str:
    return f"/api/datasets/{_dataset_ref(dataset)}/cases/{case_id}"


def _fmt_comment(comment: dict, *, indent: int) -> str:
    flag = " [resolved]" if comment["resolved"] else ""
    pad = " " * indent
    head = f"{pad}#{comment['id']} {comment['author']} · {comment['created_at']}{flag}"
    return f"{head}\n{pad}{comment['body']}"


def _authored_evaluators(evaluators: dict | None) -> dict | None:
    if not evaluators:
        return None
    return CaseEvaluators.model_validate(evaluators).model_dump(exclude_defaults=True) or None


def _case_yaml(case: dict) -> str:
    fields = {"id": case["case_id"], "input": case["input"], "expected": case.get("expected")}
    fields |= {
        "evaluators": _authored_evaluators(case.get("effective_evaluators")),
        "files": [f["key"] for f in case.get("files") or []] or None,
        "tags": case.get("tags") or None,
    }
    return yaml.safe_dump(
        {k: v for k, v in fields.items() if v is not None}, sort_keys=False, allow_unicode=True
    )


def _case_url(dataset: str, case_id: str) -> str:
    return links.build_case_url(
        _server_url(), slug(_parse(dataset, _connection().username or "")), case_id
    )


def _post_decision(dataset: str, case_id: str, action: str, comment: str | None) -> None:
    body = {"action": action, "comment": comment}
    result = _client().post(f"{_case_path(dataset, case_id)}/review", json=body).json()
    typer.echo(f"{case_id}: {result['state']}")
    if result.get("removed_from"):
        _echo_removed_from(result["removed_from"]["target"], result["removed_from"]["cases"])
    _echo_link(_case_url(dataset, case_id))


@review_app.command("request")
def review_request(
    dataset: str = typer.Argument(..., help="finance (yours) or finance@dev."),
    reviewer: str = typer.Option(..., "--reviewer", help="Reviewer username."),
    tag: list[str] = typer.Option(
        None, "--tag", help="Only cases carrying any of these tags. Repeatable."
    ),
    case_id: list[str] = typer.Option(None, "--case-id", help="Only these case ids."),
):
    """Ask a reviewer to look at cases (all cases when no selector is given).

    Example: evalkit review request finance --case-id mf-industry-07 --reviewer sme@client
    """
    body = {"selection": _selection(tag, case_id), "reviewer": reviewer}
    requested = (
        _client().post(f"/api/datasets/{_dataset_ref(dataset)}/review-requests", json=body).json()
    )
    typer.echo(f"requested review from {reviewer} on {len(requested['requested'])} case(s)")
    if requested["already_requested"]:
        typer.echo(
            f"{len(requested['already_requested'])} case(s) already waiting on {reviewer}, "
            "left as is: " + ", ".join(requested["already_requested"])
        )


@review_app.command("show")
def review_show(
    dataset: str = typer.Argument(..., help="finance (yours) or finance@dev."),
    case_id: str = typer.Argument(None, help="Case id; omit to list every case's state."),
    as_yaml: bool = typer.Option(
        False, "--yaml", help="Print only the case as YAML, with overlay evaluators applied."
    ),
):
    """Show review state for a dataset, or the case, state, changelog and comments for one case.

    Example: evalkit review show finance us10k-conv-04
    """
    client = _client()
    if case_id is None:
        for ex in client.get(f"/api/datasets/{_dataset_ref(dataset)}/cases").json():
            review = ex.get("review") or {}
            typer.echo(
                f"{ex['case_id']:<40} {review.get('state', '-'):<18} "
                f"{review.get('requested_to') or ''}"
            )
        typer.echo(CASE_HINT)
        return
    match = client.get(_case_path(dataset, case_id)).json()
    case_yaml = _case_yaml(match)
    if as_yaml:
        typer.echo(case_yaml, nl=False)
        return
    typer.echo(case_yaml)
    review = match.get("review") or {}
    typer.echo(f"state: {review.get('state', '-')}")
    if review.get("requested_to"):
        typer.echo(f"requested to: {review['requested_to']}")
    typer.echo("changelog:")
    shown_ref = slug(_parse(dataset, _connection().username or ""))
    for event in client.get(f"{_case_path(dataset, case_id)}/events").json()["events"]:
        target = f" → {event['target']}" if event.get("target") else ""
        where = f"  in {event['dataset']}" if event["dataset"] != shown_ref else ""
        typer.echo(
            f"  {event['created_at']}  {event['kind']:<18} {event['actor']}{target}  "
            f"[{event['content_hash']}]{where}"
        )
    typer.echo("comments:")
    for thread in client.get(f"{_case_path(dataset, case_id)}/comments").json()["threads"]:
        typer.echo(_fmt_comment(thread, indent=2))
        for reply in thread["replies"]:
            typer.echo(_fmt_comment(reply, indent=6))
    _echo_link(links.build_case_url(_server_url(), shown_ref, case_id))


@review_app.command("approve")
def review_approve(
    dataset: str = typer.Argument(..., help="finance (yours) or finance@dev."),
    case_ids: list[str] = typer.Argument(None, help="Case ids, one or more."),
    all_waiting: bool = typer.Option(
        False, "--all-waiting", help="Every case in the dataset waiting on your review."
    ),
    comment: str = typer.Option(None, "--comment", help="Optional note, added to each case."),
):
    """Approve one or more cases (reviewers only).

    Example: evalkit review approve finance@dev us10k-conv-04 us10k-conv-05 ·
    evalkit review approve finance@dev --all-waiting
    """
    if bool(case_ids) == all_waiting:
        raise ApiError("pass case ids or --all-waiting, exactly one")
    if all_waiting:
        client = _client()
        params = {"reviewer": client.get("/api/auth/me").json()["username"]}
        case_ids = [item["case_id"] for item in _queue_items(client, dataset, params)]
        if not case_ids:
            typer.echo("nothing waiting on you")
            return
    typer.echo(f"approving {len(case_ids)} case(s) in {dataset}")
    for case_id in case_ids:
        _post_decision(dataset, case_id, "approve", comment)


@review_app.command("request-changes")
def review_request_changes(
    dataset: str = typer.Argument(..., help="finance (yours) or finance@dev."),
    case_id: str = typer.Argument(..., help="Case id."),
    comment: str = typer.Option(..., "--comment", help="What needs to change."),
):
    """Send a case back to its author with a comment (reviewers only).

    Example: evalkit review request-changes finance us10k-conv-04 --comment "anchor the date"
    """
    _post_decision(dataset, case_id, "request_changes", comment)


@review_app.command("comment")
def review_comment(
    dataset: str = typer.Argument(..., help="finance (yours) or finance@dev."),
    case_id: str = typer.Argument(..., help="Case id."),
    text: str = typer.Argument(None, help="Comment body."),
    comment: str = typer.Option(None, "--comment", help="Comment body, instead of TEXT."),
    reply_to: int = typer.Option(None, "--reply-to", help="Comment id to reply to."),
):
    """Comment on a case, or reply to a comment.

    Example: evalkit review comment finance us10k-conv-04 --comment "which fiscal year?"
    """
    if (text is None) == (comment is None):
        raise ApiError("pass the comment as TEXT or --comment, exactly one")
    body = {"body": text if comment is None else comment, "parent_id": reply_to}
    stored = _client().post(f"{_case_path(dataset, case_id)}/comments", json=body).json()
    typer.echo(f"comment {stored['id']} on {case_id}")
    _echo_link(_case_url(dataset, case_id))


@review_app.command("resolve")
def review_resolve(
    ids: list[str] = typer.Argument(
        ...,
        metavar="COMMENT_ID",
        help="Comment id (the older DATASET CASE_ID COMMENT_ID works too).",
    ),
    undo: bool = typer.Option(False, "--undo", help="Mark the comment unresolved again."),
):
    """Resolve (or with --undo, unresolve) a comment.

    Example: evalkit review resolve 12
    """
    if len(ids) not in (1, 3) or not ids[-1].isdigit():
        raise ApiError("pass a comment id, e.g. evalkit review resolve 12")
    path = (
        f"/api/review/comments/{ids[0]}"
        if len(ids) == 1
        else f"{_case_path(ids[0], ids[1])}/comments/{ids[2]}"
    )
    result = _client().patch(path, json={"resolved": not undo}).json()
    typer.echo(f"comment {result['id']} {'resolved' if result['resolved'] else 'unresolved'}")
    _echo_link(links.build_case_url(_server_url(), result["dataset"], result["case_id"]))


def _queue_items(client: ApiClient, dataset: str | None, params: dict) -> list[dict]:
    if dataset is not None:
        params = {**params, "dataset": slug(_parse(dataset, _connection().username or ""))}
    return client.get("/api/review/queue", params=params).json()["items"]


@review_app.command("queue")
def review_queue(
    dataset: str | None = typer.Argument(
        None, help="Only this dataset: finance (yours) or finance@dev; defaults to all."
    ),
    reviewer: str = typer.Option(None, "--reviewer", help="Whose queue; defaults to you."),
    everyone: bool = typer.Option(False, "--all", help="Every case under review."),
    changes_requested: bool = typer.Option(
        False, "--changes-requested", help="Cases sent back to their authors instead."
    ),
    workspace: str | None = typer.Option(
        None, "--workspace", help="Only cases in this workspace, e.g. dev; defaults to all."
    ),
):
    """List cases waiting for review, or with --changes-requested, cases awaiting an edit.

    Example: evalkit review queue · evalkit review queue finance@dev ·
    evalkit review queue --workspace dev
    """
    if dataset is not None and workspace is not None:
        raise ApiError("pass a dataset or --workspace, not both")
    client = _client()
    params: dict = {} if workspace is None else {"workspace": workspace.removeprefix("@")}
    if changes_requested:
        params["state"] = "changes_requested"
    elif not everyone:
        params["reviewer"] = reviewer or client.get("/api/auth/me").json()["username"]
    items = _queue_items(client, dataset, params)
    if not items:
        typer.echo("nothing waiting")
        return
    for item in items:
        to = item["author"] if changes_requested else item["requested_to"]
        typer.echo(
            f"{item['dataset']:<20} {item['case_id']:<40} by {item['requested_by']:<16} "
            f"to {to or '-':<16} {item['input'][:60]}"
        )
    typer.echo(CASE_HINT)
