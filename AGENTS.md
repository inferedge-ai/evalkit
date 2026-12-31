# evalkit — agent notes

## Terms

Use this vocabulary everywhere — code, specs, PRs, UI copy.

| Term | Meaning |
| -- | -- |
| Client | Any team that runs its agents through evalkit. |
| Agent harness | The client's agent system: their agent + serving infra. Not evalkit code. |
| Harness API | The HTTP contract the client's harness implements so evalkit can drive it. |
| Custom Evaluator API | The HTTP contract the client implements to expose custom (whitebox) evaluators and gauges. |
| Case | The identity of one eval question, shared by every workspace: the YAML `id`. |
| Case version | One immutable content of a case (input, expected behaviour, evaluator config), identified by `(case, content_hash)`. |
| Dataset case | Which version of a case a dataset currently holds. |
| Suite | A directory of case YAML synced into one dataset with `evalkit sync`. The directory name is the dataset name. |
| Dataset | A named set of cases in the store, synced from YAML (kind `suite`). Every dataset belongs to a workspace. |
| Sync | One write of case YAML into a dataset, recorded as a `dataset_syncs` row. |
| Dataset README | The `README.md` at the root of a suite. Its YAML frontmatter is the dataset's metadata (`description`, `license`, `attribution`, `links`, other text keys) and the rest its README. A sync of the whole suite mirrors it: no file clears both. Never edited in the UI or the API. |
| Workspace | A named namespace for datasets, agents and remote evaluators. Either personal or shared. |
| Personal workspace | A workspace owned by one user, created with the user and named after them (`@akshat`). |
| Shared workspace | A workspace with no owner. Admins create it, e.g. `@dev`, `@prod`. There is no special canonical workspace. |
| Member | A `writer` or `reviewer` grant on a shared workspace. |
| Shared agent | An agent in a shared workspace. The server drives it. |
| Reference | How a dataset, agent or evaluator is named: `name@workspace`. The API and UI always use the full form; the CLI also takes a bare `name`, meaning your personal workspace. |
| Local run | An experiment whose agent is in a personal workspace: the user's CLI drives the harness, runs evaluators, and writes results to the server. Judge-using built-ins run on the server unless the run brings its own judge key. |
| Server run | An experiment whose agent is shared: the server's own runner drives it. |
| Developer config | `evalkit.yaml` in the client's repo: the `credentials:` map (keys for personal agents and evaluators and the judge's LLM provider), the `cases` / `fixtures` directories. Keys come from the environment. |
| Experiment | One run of one dataset against one agent (× N repetitions). |
| Run | One case executed once against the agent, in a fresh session. |
| Conversation case | A case with a `conversation` block: evalkit plays the user over several turns. One run is the whole conversation, in one session. |
| Turn | One user message and the agent's reply to it, within a conversation case. |
| User mode | Who writes the user's messages in a conversation case (`conversation.user.mode`): `scripted` (all from the case), `golden` (a fixed history, then one reply from the agent), `simulated` (an LLM after the first message) or `hybrid` (scripted messages, then an LLM). |
| Simulated user | The LLM that plays the user in `simulated` and `hybrid` cases, from the case's hidden scenario. Uses the experiment's judge unless the run sets a simulator model. |
| Pause | A point inside one run where the agent waits for its user to answer (`awaiting_input` in the Harness API). The simulated user answers and the same run continues; it is not a turn. |
| Stop judge | The judge call after an agent reply that can end a conversation early: on `success_condition`, `stop_on_stuck` or `expect`. It grades nothing. |
| Invalid run | An experiment run evalkit itself could not finish because the simulated user or the stop judge failed, or the agent refused the simulated user's answer. The reason is in `experiment_runs.invalid_reason`; it is neither scored nor counted as errored. |
| App run | A run of an agent outside any experiment: production, staging, or a developer using the agent by hand. Never "production run" when you mean "not an eval run". |
| Stored app run | An app run with an `agent_runs` row (`kind` `app`), its trajectory saved as ATIF and its gauge readings. The server stores them on each agent's schedule (`app_runs_cron`, `core/app_runs.py`), from the agent's cursor (`agents.app_runs_stored_until`): the settled sessions of every OTel agent (after importing the new traces of one with a trace source), and the runs with a final status of every shared harness agent, one per harness session (`agent_runs.session_id`). |
| Eval run | A run that answers one (experiment, case, repetition): an agent run linked from an experiment run. |
| Agent run | One execution of an agent: answer, status, trajectory, metrics. Owns the trajectory. |
| Experiment run | Links one (experiment, case, repetition) to the agent run that answers it. A resumed run points at the newest attempt. |
| Lease | A time-limited claim on a running experiment, renewed while its runner is alive. The server reaps experiments whose lease expires. |
| Trajectory | The full record of a run: messages, reasoning, tool calls/results, tokens, timing. Format: ATIF. Never "transcript". |
| Capability | A feature the harness declares in its capabilities response (`provides` / `accepts` / `limits`). Drives gating. |
| Evaluator | A scoring function. Compares expected vs actual, returns score + explanation. |
| Remote evaluator | A client-hosted evaluator reached through the Custom Evaluator API, stored in a workspace (`evalkit evaluators create`). |
| Evaluation | One evaluator's output on one run: a `score` or a `gauge` reading. |
| Server evaluator | A built-in or extension evaluator the evalkit server runs for a local or SDK run, over `POST /api/experiment-runs/{id}/server-evaluations/{name}`: one call per run per evaluator; the server scores from what it stored and returns rows, the runner publishes them. |
| Local-only evaluator | A built-in that always runs on the developer's machine (`builtin_evaluator(..., local_only=True)`): `tool_trajectory_match`, `required_tools_called`, `max_response_time`. |
| Scored on | Where an evaluation was computed: `local` (the CLI or SDK process) or `server`. A column on every evaluation, separate from its `source`. |
| Gauge | A measurement, not a score: tokens, cost, time, tool-call counts. |
| Judge | An LLM used by an evaluator to grade an answer. Chosen per experiment; the default judge applies when the run doesn't set one. Names exactly one of a registered LLM `provider` (judge-using built-ins run on the server with its stored key) or a `base_url` (bring your own key: they run locally). A server run's judge must be a provider. |
| LLM provider | An endpoint evalkit may call: a name (`openai`), a base URL, an API type (the LiteLLM provider to call it as: `openai` for any OpenAI-compatible server, `litellm_proxy`, `anthropic`, ...) and a stored key. Today only judges use providers. Admins manage them (`evalkit llm-providers`). |
| Managed provider | An LLM provider whose base URL is in the server config's `trusted_llm_endpoints`. The server makes it; nobody sees or changes its base URL, API type or key through the API, CLI or UI. |
| Default judge | The judge (provider name, model, effort, max tokens, sampling parameters) an experiment uses when it does not set its own. Set by an admin in the database (`evalkit judge-default set`, which replaces it whole). |
| Stored key | An API key saved in the database, encrypted with the server's `encryption_key`, never returned (reads show `has_api_key`). Shared agents, shared remote evaluators, LLM providers and trace sources have one. |
| Credential registry | The CLI and SDK lookup from an agent or evaluator reference to an API key, built from the `credentials:` map in `evalkit.yaml` (`agents`, `evaluators`). Used by local and SDK runs only; the server uses stored keys. A judge the run brings carries its own key (`--judge-api-key-env`, `Judge(api_key=...)`), never stored. |
| Bucket | A scorecard grouping of evaluator scores: content, trajectory, presentation, efficiency, custom. |
| Tag | A label on a case: from its YAML `tags`, its folder in the suite, or an overlay. `evalkit run --tag` (repeatable) runs the cases carrying any of the given tags. |
| Overlay | A client extension of a case in another suite: extra evaluator config attached by case id, scored only for the agents it names. |
| Review state | Unreviewed, Review requested, Changes requested or Approved. Derived from a case's current content hash and the latest decisive event at that hash; never stored as a column. Never filters a run: `evalkit run` executes every selected case. Approval in a promotion source promotes the case; personal datasets have no review state. |
| Reviewer | A member with the `reviewer` role on a shared workspace. Only reviewers approve or request changes there. |
| Changelog | The per-case list of events: synced, review requested, approved, changes requested. |
| Promotion | Approving a case in a suite of a promotion source adds that version, approved, to the same-named suite of the promotion target, with the source workspace's overlays for it. A whole-dataset sync of the source that removes a case, or changes requested on the version the target holds, removes it from the target; a removed case that comes back at an approved version is promoted again. Each change is recorded as a `dataset_syncs` row with source `promotion`. |
| Promotion source | A shared workspace an admin linked to a target (`evalkit workspaces promote-to <source> <target>`). One target per source. |
| Promotion target | The shared workspace that receives promoted cases. Fed by promotion only: `evalkit sync` and review decisions there are refused; comments stay open. One source per target, no chains. |
| Surface | The part of the agent where a problem's root cause is: a skill, a tool description, a prompt, a data source, or the infrastructure, network or model provider the agent runs on. The fix usually lands there. |
| EDD | Eval-driven development: author case → run (red) → diagnose → fix agent → re-run (green). |
| Experiment runner | evalkit's own two-phase engine (never "harness"). |
| Phoenix | Arize Phoenix, usable as a trace source. |
| Langfuse | Langfuse (Cloud, or self-hosted v4.59.0 or later), usable as a trace source. |
| ATIF | Agent Trajectory Interchange Format — Harbor's open trajectory schema. |
| SDK run | An experiment the client's own code runs with `evalkit.sdk.run_experiment`. Always a local run: the client's process drives the task and writes runs and scores through the API. |
| Harness run | An experiment driven through the Harness API, by the server (shared agent) or the CLI (personal agent). |
| Code-driven agent | An agent without a `harness_url`: the client's own code invokes it, through the task `run_experiment` calls. Only SDK runs can run it. The agent is the client's, not evalkit's. |
| Task | The client's Python function `run_experiment` calls once per case and repetition. Takes the case input, returns the answer. |
| Collector | The server endpoint that receives OTel spans over OTLP/HTTP (`/api/otel/v1/traces`). |
| Tracing token | A bearer token bound to one workspace and scoped to the collector only, for deployed agents that cannot carry a person's token. Any agent of the workspace exports with it; each span names its agent (`evalkit.agent`). Has a name, an optional description and a visible prefix (`ekt_…`). Writers of the workspace mint and revoke it (`evalkit tokens create --workspace`, Settings → Workspace → Tracing tokens). |
| Agent token | The older collector token bound to one agent (`auth_tokens` kind `agent`). No longer minted; existing ones keep exporting until they are removed. |
| Auto agent | An OTel agent the collector creates for an LLM trace whose spans name no agent; it keeps only AI spans (`openinference.span.kind`, `gen_ai.*`, `llm.*`) and refuses other unnamed spans through OTLP partial success, named `<service.name>:<earliest LLM span name>` (`unknown` for a missing part), in the tracing token's workspace or the login's personal workspace (`api/otel.py`, `core/traces/auto_agent.py`). |
| Raw span | A span exactly as the collector received it, stored verbatim in the `spans` table. |
| ESF | evalkit span format: the normalized span model (`EsfSpan`) every raw span is mapped into before conversion to ATIF. |
| Mapping | A per-agent JSON document that says which span attribute holds each ESF field, plus `answer` and `exclude_spans`. Every OTel agent has one, versioned draft → active → retired. The package ships presets to start from (`core/traces/mapping_presets/`, `evalkit traces mapping presets`): `openinference`, `gen_ai` and one per popular framework. |
| Session | The set of spans that belong to one run, grouped by the session id attribute. One run is one session. A settled trace with no session id on any span and an LLM span gets its trace id as session id in the app-run pass (`assign_trace_sessions`, `core/app_runs.py`). |
| Settled | A session whose newest span arrived longer ago than the settle window: the agent's `import_settle_seconds` when it has a trace source, otherwise `otel.settle_seconds`. The signal that no more spans are coming. |
| Pushed trajectory | An ATIF document a task returns directly, bypassing the collector. |
| Trajectory source | Where an agent's trajectories come from: `atif` (served by a harness or returned by a task) or `otel` (collected spans converted by evalkit). Recorded on the agent row and the experiment. |
| Trace source | A third-party trace store (Phoenix or Langfuse), created by an admin. Used to import history, and to get the trajectories of experiments whose agent names it in its settings (`trace_source`, `project` and an optional `trace_filter`, the store's own query for the agent's traces). Its API key is stored encrypted with the server's `encryption_key`. |
| Python evaluator | A custom evaluator written as a Python function and passed to `run_experiment`. The in-process twin of the Custom Evaluator API. |
| Try-it stack | The Compose kit in `skills/evalkit-deployment/try/`: server and Postgres judging with the developer's LLM (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`) on host port `EVALKIT_PORT` (default 8020), plus a sample agent run through an SDK run with OTel traces. For trying evalkit on one machine; never a deployment. |
| Sample agent | The try-it stack's `agent.py`: a small agent that calls the developer's LLM with one tool and emits GenAI-convention spans. Example client code, not part of the package. |
| SSO | Single sign-on: a person signs in through the IdP; the UI and CLI are public OAuth clients and the server verifies the IdP's JWT access token on every request. |
| IdP | The identity provider: the OAuth authorization server and OpenID provider an organisation runs. Configured once per server in `auth.oidc`. |
| Access token | The IdP-issued JWT a client presents as bearer. Its `aud` names evalkit. Verified against the IdP's JWKS; no `auth_tokens` row. |
| Subject | The pair `(issuer, sub)` identifying one identity at one IdP; keys the `users` row with the tenant. |
| Machine user | A `users` row bound to a machine client's subject: no password, no email, `kind` is `machine`. CI authenticates as one with the client credentials grant. |
| Tenant | One organisation's slice of the database; the public repo has exactly one, id 1. |
| Hosted evalkit | The evalkit server InferEdge runs for any organisation to sign up to, at `https://evalkit.inferedge.com`. `evalkit login` uses it unless `--url` names another server. A server someone else runs is self-hosted, never hosted evalkit. |

## Layout

- `src/evalkit/contracts/` — pydantic models for the wire contracts (ATIF, Harness API, Custom Evaluator API, case YAML, ESF and the span mapping document)
- `src/evalkit/core/` — business logic: runner (`prepare_experiment` server-side; `drive_experiment` / `evaluate_experiment` anywhere; the experiment state machine and lease), evaluators, gauges, importer, lint, scorecard, pull (`core/pull.py`, the per-run layout `evalkit runs pull` writes), run digests (`core/run_digest.py`, per-run and windowed metrics from ATIF), storing a run (`core/agent_runs.py`) and reading its gauges (`core/scoring.py`), both shared by eval runs and app runs, the app-run pass (`core/app_runs.py`), the `Blob` protocol, judge, workspace references, access rules (`core/access.py`), review (`core/review.py`, the review state model); `core/traces/` holds the mapping engine, the mapping presets (`mapping_presets/*.json`, read through `presets.py`; the only copy), the ESF → ATIF converter, the settle rule, the `SessionReader` protocol and the Phoenix and Langfuse import adapters; `core/conversation/` plays conversation cases: the turn loop, the user players, the stop judge, the harness transport, and splitting a trajectory into turns; `core/python_eval.py` runs Python evaluators
- `src/evalkit/store/` — `store/base.py` holds the store models and the runner's `Store` protocol; `store/blob.py` is the obstore `Blob`
- `src/evalkit/client/` — the runner's `Store`, `Blob` and `SessionReader` over the evalkit HTTP API (`HttpStore`, `HttpBlobStore`, `HttpSessionReader`), the sync `SyncApi`, the stored server login (`client/connection.py`) and the dataset sync helpers; used by the CLI and the SDK
- `src/evalkit/sdk/` — `run_experiment` / `evaluate_experiment`, task binding, the `@evaluator` decorator and `tracing.register`
- `src/evalkit/db/` — Postgres and the server's `Store` (`PgStore`): users, workspaces and members, tokens, agents, remote evaluators, trace sources, cases and case versions, datasets and syncs, overlays, fixture blobs, review events and comments, experiments, agent runs, experiment runs, evaluations, SQL scorecard aggregation, spans and mappings + alembic
- `src/evalkit/jobs/` — the Procrastinate job queue: `jobs/app.py` builds the app, `jobs/app_runs.py` holds the tick and the task that stores an agent's app runs, `jobs/maintenance.py` retries stalled jobs and deletes old ones; the server runs the worker (`api/jobs.py`) unless `worker.embedded` is false, and `evalkit worker` runs it as its own process
- `src/evalkit/api/` — FastAPI server (`api/otel.py` is the collector, `api/traces.py` sessions and mappings, `api/tokens.py` agent tokens, `api/runs.py` and `api/pull.py` an agent's runs, `api/mcp/` the MCP server at `/mcp`); `src/evalkit/cli/` — typer CLI (local runs, thin HTTP calls for everything else)
- `docs/user/` — the user pages (Try it locally, Quickstart, Concepts and the web UI's docs pages). The UI imports these files directly, the wheel bundles them, and `evalkit skills install` copies them to `evalkit-docs/` beside the skills, so skills link to `../evalkit-docs/<page>.md`; there is no second copy. Pages link to each other as `page.md`
- `ui/` — React web UI, bundled into the wheel as `evalkit/bundled/ui` (`paths.ui_root()`); `skills/` — distributable skills
- `mkdocs.yml`, `docs/site/` — the GitHub Pages site: MkDocs Material over `docs/user/`, hooks, theme and overrides; `mike` versions it
- `deploy/` — Dockerfile (server image build; clients deploy via the evalkit-deployment skill's bundled compose); `contracts/` — generated OpenAPI/JSON Schemas

## Layering rules

- `jobs` may import `core`, `db` and `store`, never `api`; `api` builds the worker's services and passes them in. `core` never imports `jobs`.
- `api → core → store`; `db` may import `core`, `store/base.py` and `contracts`; `cli → client → core`; `sdk → client → core`. Arrows never reverse; `core` imports neither `sdk`, `client` nor `api`; `sdk` imports nothing from `cli`. `core/traces` has no database or HTTP-server imports; the runner reaches sessions only through the `SessionReader` on `RunnerDeps`.
- Only `store/blob.py` imports obstore. `store/` never imports `core` or `db`. `client` and `cli` may import `store/base.py` (pure models and the `Store` protocol) but never `db`, `store/blob`, or any server-only package (server-only commands live behind the `evalkit[server]` extra boundary in `cli/server_commands.py`).
- The CLI never holds database or blob credentials: local runs reach the store and blob through the evalkit API. The server's API keys are stored keys, encrypted in the database with `encryption_key`; the CLI's keys live in `evalkit.yaml` `credentials:` and env.
- The base package depends on `opentelemetry-api`, the OTel SDK and the OTLP HTTP exporter; `opentelemetry-proto` is in `server`.
- evalkit code has zero knowledge of any client's agent internals: no client tool names, paths, buckets, or env vars.

## Commands

- `uv run pytest` — tests (e2e tests excluded by default)
- `uv run ruff check` / `uv run ruff format` — lint/format
- `uv run mypy src/evalkit` — types
- `cd ui && npm test` — UI tests
- `uv run python scripts/gen_schemas.py` — regenerate the OpenAPI contract docs under `contracts/` (a drift test fails CI when they're stale)
- `uv run python scripts/gen_sdk_reference.py` — regenerate `docs/user/sdk-reference.md` from the `evalkit.sdk` docstrings (a drift test fails CI when it is stale)
- `uv run --group docs mkdocs serve` — the docs site on :8000 (`mkdocs build --strict` is the CI check)
- `uv run python scripts/fetch_cost_map.py` — fetch the LiteLLM cost map (gitignored; the Docker build and the wheel build fetch it, and the server fetches it at runtime when missing)

### Local server

- `uv sync --extra server`, a Postgres database, and `skills/evalkit-deployment/config.example.yaml` copied to `config.yaml` and filled in.
- `uv run evalkit db upgrade --config config.yaml`, then `EVALKIT_ADMIN_PASSWORD=<password> uv run evalkit serve --config config.yaml` (API and UI on :8020). The server runs the job worker too; with `worker.embedded: false`, run `uv run evalkit worker --config config.yaml` beside it. The password creates `admin` on the first start. It listens on 127.0.0.1; pass `--host 0.0.0.0` when an agent or harness in Docker must reach it through `host.docker.internal`.
- `cd ui && npm run dev` serves a hot-reloading UI on :5180 that proxies `/api` to :8020.
- Without a checkout: `pip install "evalkit-py[server]"`, then `evalkit init-server` (creates the database, writes `config.yaml` + `.env`, migrates) and `evalkit serve` in the folder it made.
- `serve` and `db upgrade` load the `.env` beside `config.yaml`; the environment wins.
- A source checkout reports the plain semver; `GET /api/cli` returns `{"version", "package"}`.
- The try-it stack (`skills/evalkit-deployment/try/`, walkthrough in `docs/user/try-locally.md`) builds the image from this checkout: `docker compose up -d --wait --build`.
- `uv run python -m tests.e2e.services` serves a fake harness, custom evaluator and judge on ports 18080, 19000 and 19090, and a fake identity provider on port 19100 (issuer `http://127.0.0.1:19100`, client id `evalkit-ui`, machine client `ci` / `e2e-secret`; see `tests/e2e/README.md`), for e2e runs against a built image.

### UI changes in a PR

- Run the server and UI locally (see "Local server"; a throwaway Postgres,
  dummy keys and the fake services in `python -m tests.e2e.services` are enough).
- Click through every page and flow the PR changes and take screenshots.
- Add them to the PR description under "Screenshots" with
  `gh pr edit <n> --body-file body.md --attach ./shot.png ...`: write
  `![caption](./shot.png)` in `body.md` and gh uploads each file to GitHub and
  rewrites the link. Never commit screenshots to the repo.
- `tsc`, `vitest` and `vite build` passing is not a UI test.
- No browser `alert()`, `confirm()` or `prompt()` in new UI code: use inline
  fields or dialogs.

## Extending evalkit

Another package can serve evalkit with API routes and UI pages of its own.

**API routes.** Build the app with `create_app(cfg, ui_dist=..., resolve_tenant=...)`,
then add plain FastAPI routes with `app.include_router(...)`.

- The UI is served by FastAPI's `app.frontend()`, which is tried only after
  every other route, so routes added after `create_app` answer GET.
- evalkit's routes come first and win a path clash, including ones with
  parameters such as `/api/agents/{ref}`. Keep yours under a prefix of your own
  (`/api/billing/...`).
- A route that needs a signed-in user is added with
  `dependencies=SIGNED_IN` from `evalkit.api.auth`; without it the route is
  public. `SIGNED_IN` covers path operations (`@router.get` and the like), not
  `router.add_route()` or mounts. A handler that needs the user takes
  `CurrentUser`; an admin-only one takes `AdminUser`.
- To answer the config per request, for example per tenant, replace `get_config`
  (`evalkit.api.deps`) in `app.dependency_overrides`. To decide only the
  private-address rule (`allow_private_endpoints`) per request, replace
  `get_allow_private_endpoints` from the same module instead: every
  private-address check of a request reads it, and each runs on a signed-in
  route, so the replacement may take `CurrentUser`. Jobs have no request, so
  the worker never calls a replaced dependency. To decide the rule per tenant
  for requests and jobs alike, pass
  `create_app(..., resolve_allow_private_endpoints=...)`: a sync or async
  function from a tenant id to a bool. The default
  `get_allow_private_endpoints` and the worker (app-run passes and their
  trace imports) both call it; a worker process started with
  `run_worker(create_app(cfg, resolve_allow_private_endpoints=...).state)`
  (`evalkit.api.jobs`) uses it too. A URL whose origin is in the config's
  `trusted_endpoints` passes every check whatever it returns, and so does an
  LLM provider whose exact base URL is in `trusted_llm_endpoints`. A provider
  at such a base URL is managed: provider responses show it with
  `managed: true` and `base_url: null`, and the routes refuse to create one or
  to change its base URL, API type or key (403). Make one by writing it with
  `LlmProviderStore.create`. Both lists are read through `get_config`, so set
  them on the `Config` you pass to `create_app`, and
  on every config a replaced `get_config` returns. `create_app` refuses a bad
  entry only in the config passed to it, so build any other config with
  `Config.model_validate`, not `model_copy`.

**Evaluators.** `create_app(..., extension_evaluators={name: evaluator})` registers
evaluators for every tenant. Each is a `PythonEvaluator`, which a case selects by
naming it under `evaluators.custom`; with `uses_judge=True` its function also gets
an `EvaluatorJudge` for the experiment's judge (`core/python_eval.py`). Server runs
score them, after a Python evaluator passed to the run and a remote evaluator of
the agent's workspace with the same name (`_evaluate_run` in `core/runner.py`).
A local or SDK run has no code for them: it reads their names from
`GET /api/extension-evaluators` and asks the server to score each one, as it does
for a server evaluator. One that uses the judge needs a provider judge: with a
judge the user brings, the server refuses the experiment when it is created,
before any agent call. Built-ins and the run's own Python evaluators are not
affected.
`tests/api/test_extension_evaluators.py` shows one end to end.

**MCP tools.** `create_app(..., mcp_extensions=[McpExtension(register, instructions)])`
adds tools to the MCP server at `/mcp` (`McpExtension` is in `evalkit.api.mcp.server`).

- `register(mcp, state)` is called once at startup, after evalkit's own tools, and
  declares tools on the FastMCP server with `@mcp.tool`. `state` is the app's
  state. A tool named like one already registered stops the server from starting.
- `instructions` is appended to the server's instructions, after a blank line.
  Use it to say what the tools are for, as evalkit's "Tools by category" does,
  in a few lines: every extension's text is added, and some clients cut long
  instructions short.
- From `evalkit.api.mcp.tools`: `load_tenant_stores(state)` returns the stores of the
  caller's tenant, read from their token; `READ_TOOL` holds the registration
  arguments of a read-only tool (`@mcp.tool(description=..., **READ_TOOL)`);
  `fail(code, detail)` builds the error a tool raises, which the caller reads as
  `<code>: <detail>`; and `@expected_errors`, under `@mcp.tool`, turns an
  `HTTPException` and evalkit's unknown-agent, unknown-experiment and
  unknown-workspace errors into such errors.
- A tool may also write. Register it without `READ_TOOL`, with annotations
  that say what it does (`read_only_hint=False`, and `destructive_hint` when it
  deletes or overwrites), and check the caller's rights in the tool, for
  example with `can_write`: evalkit's own tools only read, so nothing checks
  write access for it.
- `READ_TOOL` also marks the tool as always loaded (`anthropic/alwaysLoad`), so
  a client that honours it puts the tool's name, description and schema in the
  context of every session connected to `/mcp`. Add few tools and keep their
  descriptions short.
- Every caller of `/mcp` is signed in, and a signed-in user may read everything
  in their tenant (`can_read` in `core/access.py`), which is what evalkit's own
  tools return. A tool reads only the caller's tenant through `load_tenant_stores`;
  one that should show less than that checks it itself. `register` gets the
  whole app state, as a route added with `include_router` does.
- `tests/api/test_mcp_extensions.py` shows one end to end.

**Datasets.** A route of the other package writes a dataset with `import_cases`
(`core/importer.py`) and `source=SyncSource.EXTENSION`, as evalkit's sync route
does (`api/imports.py`). `import_cases` does no access checks, so the route does
its own with the helpers in `api/access.py`. Pass `readme=DatasetReadme(...)`
(`core/dataset_readme.py`) to set the dataset's README and metadata. While a dataset's
latest sync has that source, only the extension changes it: `evalkit sync` and
promotion into it answer 409, and case review does not apply, so its cases are
never promoted either. The reverse holds too: an extension cannot replace a
dataset whose latest sync is a user's. Both are checked inside the sync
transaction (`check_writer` in `db/cases.py`), under a lock on the dataset row.

**Tables.** A package that needs tables of its own keeps them in the same
database, as its own alembic branch. It declares the folder of its revisions in
the entry point group `evalkit.migrations`, as `package:folder`:

```toml
[project.entry-points."evalkit.migrations"]
billing = "billing.migrations:versions"
```

- The first revision has `down_revision = None` and a branch label of the
  package's own (`branch_labels = ("billing",)`). A revision that needs one of
  evalkit's tables names the evalkit revision that creates it in `depends_on`.
- Every command that reads the revisions (`evalkit db upgrade`,
  `evalkit serve`, `evalkit worker`) fails with an error that names the entry
  point when its folder does not exist or its first revision has no branch
  label, and with an error that names the revision id when two revisions
  share one.
- With the package installed, `evalkit db upgrade` applies its branch with
  evalkit's own, and `evalkit serve` and `evalkit worker` refuse to start until
  it is applied. `alembic_version` holds one row per branch.
- Prefix the package's tables with its name, and start every revision id with
  the branch label (`billing_0001` under `branch_labels = ("billing",)`); a
  revision whose id does not is refused, since it could clash with a revision
  evalkit adds later. evalkit's
  migrations never touch a table they did not create, and with a package's
  branch installed `alembic revision --autogenerate` ignores every table
  evalkit has no model for.
- Before uninstalling the package, downgrade its branch, which drops its
  tables and its row in `alembic_version`:
  `evalkit db downgrade --revision billing@base`, or
  `downgrade_migrations(db_url, "billing@base")` (`evalkit.db.session`) from
  the package's own code. Otherwise `evalkit serve` and `evalkit worker`
  refuse to start, naming the revision this install does not have, and
  `evalkit db upgrade` cannot fix it; installing the package again does. The
  same error shows when an older evalkit starts on a database a newer one
  migrated.

**Jobs.** evalkit's tasks are on the queues in `EVALKIT_QUEUES`
(`evalkit.jobs.app`), and both of its workers, the one inside `evalkit serve`
and `evalkit worker`, listen to those queues only. A package puts its tasks on
a queue of its own (`blueprint.task(queue="billing")`) and runs a worker that
listens to it, with `run_worker` from `evalkit.api.jobs`:

```python
await run_worker(
    create_app(cfg).state,
    queues=("billing",),
    blueprints={"billing": blueprint},
    additional_context={"ledger": ledger},
)
```

- `blueprints` maps a namespace to a Procrastinate blueprint; the task above
  is then named `billing:<name>`. A task reads `additional_context` from its
  job context, beside evalkit's services under `SERVICES`
  (`evalkit.jobs.app_runs`), which `run_worker` always adds
  (`app_run_services(state)`).
- With `queues=("billing",)` the worker runs beside evalkit's own, which
  leaves the `billing` jobs waiting for it, whether `worker.embedded` is true
  or false. With `queues=(*EVALKIT_QUEUES, "billing")` it replaces evalkit's
  worker: set `worker.embedded: false` and do not run `evalkit worker`.
- A task with no `queue` lands on Procrastinate's default queue, which is
  evalkit's: a worker without the package's tasks takes the job and marks it
  failed.
- Only a worker that has the package's blueprint defers its periodic tasks,
  whatever queues it listens to.
- evalkit's maintenance tasks cover every queue: a job whose worker died goes
  back to waiting on its own queue, up to five times, and finished jobs are
  deleted after `worker.job_retention_hours`.
- A package that needs more than this builds the app itself with
  `build_job_app`, adds blueprints with `add_tasks_from` and passes
  `queues` to `run_worker_async`.

**UI pages.** The UI takes extra pages and nav items from
`ui/src/extensions/index.tsx`, which exports `extensions` of type
`UiExtensions` (`ui/src/lib/extensions.ts`). In evalkit it is empty.

- Clone evalkit at the tag `vX.Y.Z` of the `evalkit-py` the server runs, replace
  the `ui/src/extensions/` folder with yours, build the UI there
  (`npm ci && npx tsc -b && npx vite build`) and pass `ui/dist` as `ui_dist`.
  `tsc -b` checks your pages against evalkit's types. A Vite alias to a module
  outside `ui/` does not work: imports in that module, such as `react`, do not
  resolve.
- `routes` render for signed-in users inside the app shell, beside the left
  sidebar. Start each page with `PageHeader` from
  `@/components/widgets/PageHeader` (title, description, breadcrumbs,
  actions), and show an empty state with `Empty` from
  `@/components/widgets/Empty`. On a Settings page, `PageHeader` puts the
  title and actions at the top of the page's column instead of a bar across
  the page.
- `publicRoutes` render for everyone, as evalkit's `/docs` pages do: on
  their own for a signed-out visitor, and inside the app shell for a
  signed-in person. They suit pages such as terms of use or pricing; their
  data must come from public endpoints. A public route with the same path as
  one of evalkit's, `/` included, loses to evalkit's page.
- Signed-out pages have no evalkit bar. A `landingPage` or public route
  draws its own header and landmarks (`header`, `main`, `footer`), inside a
  plain scroll container that fills the window, so a `sticky top-0` header
  stays put. `useOptionalMe` from
  `@/shell/capabilities` returns `null` for a signed-out visitor, so a page
  can draw its header only then; `useTheme` from `@/shell/theme` (`theme`,
  `toggle`) gives it a theme switch. `Lockup` from
  `@/components/widgets/Logo` is evalkit's logo; size it with `className`
  (default `h-6`). Its colours follow the `dark` class, so it renders the
  dark version inside any element with that class. The favicon is served at
  `/favicon.svg`.
- `landingPage` is what a signed-out visitor sees at `/`; the evalkit link on
  the sign-in card and the signed-out docs page then goes to `/`. Signing
  out lands there. A signed-in person at `/` still gets the workspace
  list, and a signed-out visitor opening any other page, such as
  `/experiments/12`, still goes straight to sign-in and back. With
  `landingPage: null`, `/` sends a signed-out visitor to sign in and
  signing out lands on `/login`.
- Link to sign-in with `SignInLink` from `@/auth/SignInLink` (`next`,
  default `/`; `prompt`; `className`). It opens `/login`, which starts
  sign-in at once even right after a sign-out in that browser; a plain link
  to `/login` then stops at "You're signed out". `/login?prompt=<value>`
  passes `prompt` to the identity provider's authorize request, so
  `<SignInLink prompt="create">` opens the provider's sign-up form where it
  supports OpenID Connect Prompt Create.
- To call another API as the signed-in person, list it in the server's
  `auth.oidc.ui_resources`; the web UI's sign-in then names it after
  evalkit's own API. A page gets a token for it with
  `getApiToken(resource)` from `@/auth/apiToken`. It returns `null` when
  nobody is signed in through the identity provider or the provider refuses,
  for example a session from before the setting; offer `SignInLink` then. It
  throws for an API not in `ui_resources`. It refreshes with the person's
  refresh token under the same cross-tab lock as evalkit's own refresh,
  stores the rotated refresh token, keeps evalkit's access token, and reuses
  the token until a minute before it expires.
- Pages may use the shadcn components in `@/components/ui/` (`Button`,
  `buttonVariants`, `Card` and the rest), which keep shadcn's names and
  props.
- evalkit's stylesheet imports `ui/src/extensions/styles.css` after Tailwind,
  `tw-animate-css`, shadcn's `@custom-variant`s and the fonts, so the
  `@import`, `@source` and `@theme` rules in it join evalkit's Tailwind build.
  Put the CSS of a component library your pages use there. Plain CSS rules,
  such as a library's reset, go in `@layer components` (or
  `@import "…" layer(components)`): CSS outside a layer beats every Tailwind
  utility in the app. `@source` and `@theme` can't go in a layer. The folder
  must have the file, even empty: `vite build` fails without it.
- `useTheme` from `@/shell/theme` returns `theme`, the theme on screen
  (`light` or `dark`), and `choice`, what the person picked: a `ThemeChoice`,
  `system`, `light` or `dark`, saved in the browser. With nothing saved it is
  `system`, which follows the operating system's setting as it changes.
  `setChoice`
  picks one, as the account menu's System, Light and Dark do, and `toggle`
  picks the opposite of the theme on screen.
- A `NavItem` may set `icon`, a `lucide-react` icon; the collapsed sidebar
  shows a puzzle piece for one without. `nav` items get a sidebar section of
  their own after Observe; one that sets `section` (`"Evaluate"` or
  `"Observe"`) goes at the end of that section instead.
- The Settings sidebar has four sections, in this order: Account,
  Organization (admins only: who can sign in), App settings (admins only:
  evalkit's setup for every workspace, which takes no pages of yours) and
  Workspace (the one the person has open).
- Settings pages go in `accountSettings` (everyone), `workspaceSettings`
  (everyone, optional) and `organizationSettings` (admins only). Each is a
  `SettingsPage`: `name`, `label`, optional `icon` and `element`. The page
  renders at `/settings/<name>` inside the Settings area, with its sidebar,
  after evalkit's own items in that section, in a centred column
  (`max-w-4xl`). A Workspace page is about the workspace the person has
  open: read it with `useWorkspace` from `@/shell/workspace`. Switching
  workspace mounts a Workspace page again, so its state starts from the new
  workspace; account and organization pages keep theirs. A name is
  lowercase letters, digits and dashes. evalkit drops a page whose name
  isn't, is one of its own (`workspace`, `users`, `workspaces`,
  `trace-sources` and `llm-providers`), or is already taken by an earlier
  page in the three lists, `accountSettings` first, then
  `workspaceSettings`. `organizationSettings` only hides the item from
  non-admins, and `workspaceSettings` checks nothing; the page and its
  endpoints must check who may use them.
- Every `nav` item and every Settings page the person can see is a page in
  ⌘K search.
- `useRunSidebar`, optional, is a React hook the agent run page
  (`/runs/:agent/:runId`) calls with `{agent, runId}`. The
  `RunSidebarSection`s it returns (a title and items) are listed in the
  trajectory viewer's sidebar, above Prompts. An item with a `stepId` jumps to
  that step when clicked, in the trajectory its `tab` names (`"main"`, the
  default, or a subagent's trajectory id); one with `to` links to that page;
  any other is plain text, as is one whose step or trajectory the run does not
  have. An item is a `RunSidebarItem`, which takes `stepId` or `to`, never
  both. When the viewer's thinking, tool calls or system filter hides the
  step, the jump turns that filter back on and leaves the others as they are.
  The hook's argument is a `RunRef`. A page
  of the package can show a run the same way with `TrajectoryViewer` from
  `@/runs/TrajectoryViewer` (`doc`, an `AtifTrajectory` from `@/lib/types`,
  and `sections`).
- Keep the folder path, the `extensions` export, `UiExtensions`,
  `useRunSidebar`, `RunRef`, `RunSidebarSection`, `RunSidebarItem`,
  `TrajectoryViewer`'s `doc` and `sections`, `AtifTrajectory`,
  `workspaceSettings`, `ui/src/extensions/styles.css`, `useWorkspace`,
  `PageHeader`, `Empty`, `SignInLink`, `useOptionalMe`, `useTheme` (and its
  `theme`, `toggle`, `choice` and `setChoice`), `ThemeChoice`,
  `Lockup`, `/favicon.svg`, `/login`'s `next` and `prompt`, `getApiToken`,
  `auth.oidc.ui_resources`, `SIGNED_IN`, `get_config`,
  `get_allow_private_endpoints`, `resolve_allow_private_endpoints`,
  `extension_evaluators`, `PythonEvaluator`,
  `mcp_extensions`, `McpExtension`, `load_tenant_stores`, `READ_TOOL`, `fail`,
  `expected_errors`,
  `EvaluatorJudge.ask`, `import_cases`, `DatasetReadme`, `parse_dataset_readme`,
  `DatasetAbout` (`@/evals/DatasetAbout`), `SyncSource.EXTENSION`, `StoresDep`,
  `workspace_ref`, `require`, `ensure_active`, `load_actor`, `can_write`,
  the `evalkit.migrations` entry point group, the ids of evalkit's own
  revisions (packages name them in `depends_on`), `downgrade_migrations`,
  `build_job_app`, `EVALKIT_QUEUES`, `run_worker` (and its `queues`,
  `blueprints` and `additional_context`), `app_run_services` and `SERVICES`
  stable: other packages build against them.

**AG Grid Enterprise.** evalkit's tables are AG Grid Community grids
(`ui/src/lib/DataGrid.tsx`), and evalkit never imports `ag-grid-enterprise`,
whose licence is commercial. A package that extends evalkit can turn
Enterprise on from its extensions folder: in the clone, install
`ag-grid-enterprise` at exactly the `ag-grid-community` version evalkit
installs (`npm ls ag-grid-community`), then in `ui/src/extensions/index.tsx`
register `AllEnterpriseModule` with `ModuleRegistry.registerModules` and set
the licence key with `LicenseManager.setLicenseKey`. Features that need
per-table grid options, such as the side bar or pivoting, aren't exposed yet.

## CI

- **Open pull requests as drafts** (`gh pr create --draft`). CI skips drafts, so run the tests locally and mark the PR ready (`gh pr ready <number>`) when it should be reviewed and run CI.

`.github/workflows/ci.yml` runs on PRs to `develop`/`main` (non-draft; jobs are
path-filtered against the PR base) and on pushes to `develop`:

- `python` — `ruff check`, `ruff format --check`, `mypy src/evalkit`, `pytest -n auto`
- `ui` — `npm ci`, `tsc -b`, `vitest run`, `vite build` in `ui/`

## Release

- `.github/workflows/publish.yml` runs on pushes to `develop` and `main`.
  When code changed (`src/`, `ui/`, `docs/user/`, `skills/`, `contracts/`,
  packaging, Dockerfile), it builds the server image and pushes it to
  `ghcr.io/inferedge-ai/evalkit`, tagged with the full git sha and the branch
  name. It always builds the wheel (web UI included) as a workflow artifact,
  and on `main`, when code changed, it publishes it to PyPI as `evalkit-py` (job `pypi`,
  trusted publishing through the `pypi` environment).
- `main` only: the image is also tagged with the version, and the workflow
  creates GitHub release `vX.Y.Z` with the wheel attached and the version's
  `CHANGELOG.md` section as notes.
- Deploying an image is the operator's job; nothing here deploys.
- Version string: `main` builds are `MAJOR.MINOR.PATCH`; every other build is
  the PEP 440 pre-release `MAJOR.MINOR.PATCH.dev<run number>`. Git holds the
  plain semver in `pyproject.toml`; the workflow stamps `.devN` with
  `uv version` before building the image and the wheel, so both share one
  version. Feature PRs never bump it: `develop` builds carry the last
  released semver plus `.devN`.
- Releasing: a PR into `develop` bumps `pyproject.toml` and rewrites the
  `## Unreleased` changelog section into the new version's release notes
  (see Changelog); then a `develop → main` PR (merge commit, not squash)
  ships it. CI's `version` job blocks a PR into `main` unless the version
  was bumped above `main`'s and the changelog has that section. Entries that
  land under `## Unreleased` while the release PR is open ship in that
  release without notes; work them into the version's section if they
  matter. Bump MAJOR
  when the CLI and server can no longer talk, MINOR for new commands,
  endpoints or fields, PATCH otherwise.
  While evalkit is on `0.x`, a MINOR difference also counts as incompatible:
  the CLI refuses every command except `evalkit update --server <url>`.
- PyPI is the only package index. `GET /api/cli` returns the server's
  version; every response carries `X-Evalkit-Version`. The CLI compares it to
  its own version on every call, and `evalkit update` reinstalls
  `evalkit-py==<server version>` from PyPI.
- The docs site: `ci.yml`'s `python` job runs `mkdocs build --strict` on PRs;
  `publish.yml`'s `docs` job deploys it with `mike` to the `gh-pages` branch,
  `dev` from `develop` and `X.Y.Z` (alias `latest`) from `main`.

## Writing

For docs, the changelog, help text, UI copy, error messages and PR titles
and bodies, whoever writes them:

- Plain language. Lead with what changed or what to do. No epigrams, and no
  sentence built for effect.
- Describe behaviour as a flow: who does what, on which page, command or
  endpoint, and what they see after. Not "the write is refused" but "an
  admin runs `evalkit users add bob` and the server answers 400".
- Name things with the vocabulary in Terms, never a label invented while
  working on the change.
- Docs and code comments describe the current state: no "used to", no
  migration story, no PR, review round or issue id. History goes in the
  changelog, commits and PRs.
- This repo is public: name no customer, organisation, private repository
  or person.

## Changelog

`CHANGELOG.md` is evalkit's release notes: one section per released version,
newest first, plus `## Unreleased` at the top. The GitHub release `vX.Y.Z`
uses the version's section as its notes, word for word.

**While developing.** Every PR that changes behaviour, an interface, a
dependency, the schema, packaging or the build adds an entry under
`## Unreleased`, in the same PR. An entry says what changed and, when it is
not obvious, why; it names the command, flag, endpoint, field or config key,
and anything refused or different from before. These entries are notes for
whoever writes the release. Test-only changes and refactors with no visible
effect need none.

**At release.** The release PR replaces `## Unreleased` with the version's
section, written for the people who use and run evalkit rather than for
its reviewers:

```markdown
## X.Y.Z

_Released YYYY-MM-DD._ One or two sentences on what the release is about.

### Before you upgrade

### Features

### Improvements

### Fixes
```

- **Before you upgrade:** only what a reader must do: `evalkit update`
  (every 0.x minor release), a migration to run before the server starts,
  a removed flag, config key, field or extra, a renamed endpoint, a change
  a package extending evalkit must follow. Leave the heading out when there
  is nothing to do.
- **Features:** what people can do that they could not before.
- **Improvements:** what already existed and now works better or
  differently.
- **Fixes:** what was broken and now works, as "Fixed <what went wrong>",
  naming the version that broke it when it was a regression.
- One bullet per change a user would notice, one or two sentences, starting
  with a bold area: **Web UI**, **CLI**, **SDK**, **Server**, **Sign-in**,
  **Tracing**, **Evaluators**, **Review**, **Docs**, **Packaging** or
  **Extending evalkit**. The PRs of one piece of work are one bullet: a
  redesign is one bullet, not one per page.
- Name what a reader finds and uses (a command, flag, page, endpoint or
  config key); leave out how it is built (libraries, file paths, internal
  names) unless the reader installs, imports or configures it.
- Leave out test-only changes, refactors and small doc edits. Every
  breaking change, removal and security fix stays in.
- Leave out an empty part. The heading line stays exactly `## X.Y.Z`: CI's
  `version` job and `publish.yml` match it, so the date goes on the line
  under it.

## Specs and plans

Design specs, implementation plans and other planning documents are not
checked in to this repo. Share them in the pull request instead: paste them
into the description or link to them.

## Code style

- No new docstrings or inline comments unless they state a constraint the code cannot show. Code is the single source of truth. The one exception: the public `evalkit.sdk` API (`evalkit.sdk.__all__`) has Google-style docstrings, because they are its published reference.
- f-strings everywhere except stdlib logging (`%s` placeholders); structlog uses plain kwargs.
- `X | None`, never `Optional[X]`. No local imports. No try/except unless the spec calls for it (fail fast).
- Manage deps with `uv add` / `uv remove`; run tooling via `uv run`.
