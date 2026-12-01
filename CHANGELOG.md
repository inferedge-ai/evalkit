# Changelog

## Unreleased

### Before you upgrade

- **Server:** Stop the server, then run `evalkit db upgrade` (migrations 0024
  to 0028). It now also creates the job queue's tables
  (`procrastinate_*`), which need Postgres 13 or later. Migration 0024
  first builds an index on `spans (agent_id, received_at)` without blocking
  writes; when that build is interrupted, run `evalkit db upgrade` again and
  it drops the unfinished index and builds it anew. It then moves every
  evaluation from its experiment run to that run's agent run. While it does,
  it holds exclusive locks on `agents`, `agent_runs` and `evaluations` for as
  long as rewriting and indexing every evaluation takes, so a server left
  running cannot read or write them.
- **Server:** `evalkit serve` runs a job worker in its own process and opens 5
  more Postgres connections for it at the defaults
  (`worker.concurrency + 3`). Finished jobs stay in `procrastinate_jobs` for
  7 days (`worker.delete_jobs`, `worker.job_retention_hours`).
- **Packaging:** `evalkit-py[server]` installs Procrastinate 3.12 (`>=3.12,<3.13`).
  Its version decides the job queue's tables, so a later minor comes with an
  evalkit release that names the `evalkit db upgrade` to run.
- **Server:** A harness of a shared agent that lists its runs
  (`provides.run_listing`) must apply `until` on `GET /runs` and return only
  runs created before it. The server stores no app runs of a harness that
  ignores it once more than 10,000 runs wait to be stored.
- **Server:** `POST /api/datasets/{ref}/cases/{case_id}/review` now returns
  `promoted_to` as `{"target": "finance@prod", "cases": ["case-1"]}` instead
  of the target name, and the new `removed_from` in the same shape, matching
  the `POST /api/sync` report. Update any client that reads `promoted_to`.
- **Server:** Migration 0028 adds an API type to LLM providers, `openai` for
  existing ones.
- **Server:** Migration 0028 also means an older server can no longer read
  the default judge or experiments saved by this one (they carry `api_type`
  and `params`), so roll back the database with the server.
- **Evaluators:** A judge's `reasoning_effort` and `max_tokens` are now unset
  by default and sent only when set (they were `high` and `32768`), and
  `evalkit judge-default set` replaces the whole default judge, so set the
  options you want again. `PATCH /api/judge-default` is removed; use `PUT`.
- **SDK:** To re-score an experiment that brought its own judge before this
  release, pass the judge it stored, with `reasoning_effort="high"` and
  `max_tokens=32768`, to `evaluate_experiment`; a judge without them is
  refused as a different judge.
- **Extending evalkit:** A package that builds `JudgeSettings(provider=...,
  model=...)` itself now gets no effort and no max tokens; set them if it
  relied on the old defaults.

### Features

- **Extending evalkit:** `create_app` takes `resolve_allow_private_endpoints`,
  a sync or async function from a tenant id to whether that tenant may use
  private addresses. Requests and the job worker both ask it, so a package
  that narrows `allow_private_endpoints` per tenant passes it here: a
  replaced `get_allow_private_endpoints` covers requests only, since jobs
  have no request. Without it, both use the config's
  `allow_private_endpoints`. `get_allow_private_endpoints` now takes the
  signed-in user.
- **Server:** One pass over an agent's app runs gets 10 minutes. After that
  the worker stops it, logs "stopped after 600 seconds", keeps the runs it
  stored and moves the agent's cursor past them, and the next pass carries
  on. A scheduled trace import that is cut off this way shows as failed on
  the Import tab, and the next pass continues the same import from the
  progress it recorded, so a range too long for one pass is read over
  several. A scheduled import that failed for another reason, such as a
  trace source that is down, is started again from its start, as before.
- **Server:** At the start of every pass over a shared harness agent, the
  worker checks the agent's harness URL against the private-address rule of
  the agent's tenant (`allow_private_endpoints`, `trusted_endpoints`). When
  the URL is refused the job fails and calls nothing.
- **Server:** evalkit stores the app runs of every shared agent that has a
  harness URL and serves its own trajectories. Every 5 minutes the server
  lists the harness's runs created since its last pass (`GET /runs`), reads
  each one's status (`GET /runs/{id}`) and stores those with a final status:
  the trajectory and the gauge readings, as for agents that send traces. A
  harness that groups runs with `session_id` gets one stored app run per
  session; when the session gets a newer run, that stored run is replaced. An older
  run of the session that a later pass lists again is skipped. A
  run that is still running is looked at again by the next pass, for up to 24
  hours. A pass stores at most 100 runs, makes one request at a time and
  retries a 429 or a 5xx; when the harness cannot be reached, the pass stops
  and the next one carries on. When the harness keeps answering an error for
  one run, the pass stores the others and asks for that run again for up to
  24 hours, then stores it without a trajectory. The server lists 6 hours of
  runs at a time with `since` and `until`, so a harness must apply `until`:
  when a listing of more than 10,000 runs holds one created at or after
  `until`, the pass stops, stores nothing and the worker logs "the harness
  ignores until".
  Runs of experiments are not stored again. A harness
  with one run id per session and no `session_id` is stored once: later
  messages do not update it.
- **Server:** `evalkit worker --config config.yaml` runs the job worker as its
  own process. Set `worker.embedded: false` so that `evalkit serve` runs none.
  The worker needs the server's config and environment and no port; it stops
  at start when the schema is behind, and on `SIGTERM` it lets running jobs
  finish. Several may run at once.
- **Server:** A scheduled pass is no longer skipped when the worker was busy
  or down at its minute. The worker checks the schedules every minute, ahead
  of waiting passes, and starts a pass for every agent whose schedule matched
  any minute since its last check, going back 24 hours at most. An agent gets
  one pass however many of its minutes were missed. The time of the last
  check is kept in the new `job_ticks` table (migration 0027).
- **Server:** Each agent has its own schedule and start time for storing app
  runs. The agent form has "App runs schedule" (a cron expression of five
  fields, in UTC, `*/5 * * * *` by default), "Store app runs since" (one day
  ago by default) and, for a shared harness agent, "Runs per pass" (100 by
  default, 1,000 at most). The agents API answers 422 to a larger
  `settings.app_runs_per_pass` and 400 to an `app_runs_since` in the future,
  and the form shows both as errors. The same are `--app-runs-cron`, `--app-runs-since` and
  `--app-runs-per-pass` on `evalkit agents create` and `evalkit agents edit`,
  and `settings.app_runs_cron`, `app_runs_since` and
  `settings.app_runs_per_pass` on the agents API, which answers 400 to a
  schedule that is not a cron expression. Every agent read carries
  `app_runs_stored_until`; saving an earlier "Store app runs since" makes the
  next pass go back to it.
- **Server:** A stored app run that has no trajectory, because the agent's
  mapping read no steps from its spans or the harness answered 404, is read
  again when a pass lists it. After fixing a mapping, set "Store app runs
  since" to an earlier time and the next pass fills in the trajectories and
  gauges of those runs. Its note now names the mapping version and the
  `evalkit traces check` command to run.
- **Server:** One app run that cannot be stored no longer stops the pass for
  its agent. The server logs the error, stores the run without a trajectory
  with the error as its note, and stores the others. After three such
  failures in a row it stops the pass and leaves it to the next one, since
  the cause is then likely storage and not the runs. A later pass
  tries those runs again, and they do not count towards its three in a row.
  When a run fails again in a pass that stored at least one other run, it
  keeps its error note, gets trajectory status `invalid` and is not read
  again, so runs that always fail cannot hold the runs after them. When a
  pass stored nothing, as in a storage outage, it gives up no run and the
  next pass starts from the same place. This applies only to a run stored
  with such an error: a run without a trajectory for another reason (its
  mapping read no steps, the harness answered 404) is still read again
  whenever a pass lists it. While three harness runs in a row that are
  younger than 24 hours keep failing, the runs after them wait until those
  three are 24 hours old.
- **Tracing:** For an agent with a trace source, the server imports the
  agent's new traces from Phoenix or Langfuse every 5 minutes, before it
  stores their sessions as app runs. The import shows on the agent's Import
  tab as "by schedule" (`created_by` is null on `GET
  /api/agents/{agent}/imports`). It starts 15 minutes before the previous
  scheduled import ended, and the first goes back one day. One scheduled
  import reads at most 6 hours of traces, so a long gap is caught up over
  several passes. A pass starts no
  import while another is running for the agent. Before each import the job
  checks the trace source's URL against the private-address rule of the
  agent's tenant, and the job fails when the URL is refused.
- **Tracing:** evalkit stores the app runs of every agent whose trajectories
  come from traces. Every 5 minutes the server looks at the sessions that
  received spans since its last pass, and stores each settled one that is not
  an eval run: its trajectory as ATIF and its gauge readings (tokens, cost,
  duration, tool calls, errored tool calls, subagents, turns). The run page
  shows the readings under the header, and
  `GET /api/agents/{agent}/runs/{run_id}/evaluations` returns them. The first
  pass for an agent goes back one day. A session that gets more spans after it
  was stored is stored again by the next pass that finds it settled: its
  trajectory and gauge readings are replaced. A session with no new spans is
  left as it is.

- **Extending evalkit:** A package built on evalkit can add tools to the MCP
  server at `/mcp` with `create_app(mcp_extensions=[McpExtension(...)])`: a
  function that registers the tools, and text appended to the server's
  instructions. A tool named like one of evalkit's stops the server from
  starting. A tool gets the caller's stores with `load_tenant_stores`.
  evalkit's own tools only read; a package's tool may write, and then checks
  the caller's rights itself.
- **Extending evalkit:** A package's UI can add sections to the sidebar of the
  run page's trajectory viewer, above Prompts, through `useRunSidebar` in its
  `UiExtensions`. Each item can jump to a step, in the main trajectory or a
  subagent's, or link to a page, never both: `tsc -b` refuses an item with
  `stepId` and `to`. When the thinking, tool calls or system filter hides the
  step, the jump turns that filter back on and leaves the others as they are.
  An item whose step the run does not have is plain text. `TrajectoryViewer`
  takes the same sections as `sections`.

- **Extending evalkit:** A package built on evalkit can keep tables of its own
  in the same database. It declares its alembic revisions in the entry point
  group `evalkit.migrations`; `evalkit db upgrade` then applies them with
  evalkit's own, and `evalkit serve` and `evalkit worker` refuse to start until
  they are applied. These commands fail with an error that names the entry
  point when its folder does not exist or its first revision has no branch
  label, and with an error that names the revision id when two revisions share
  one or when a package's revision id does not start with its branch label. When the database holds a revision this install does not have,
  `evalkit serve` and `evalkit worker` say it was applied by a newer evalkit
  or by a package not installed here.
  A package can also run jobs of its own on evalkit's job queue. It puts its
  tasks on a queue of its own (`blueprint.task(queue="billing")`) and starts a
  worker for it with `run_worker` (`evalkit.api.jobs`), which takes `queues`,
  `blueprints` and `additional_context`. evalkit's workers, the one in
  `evalkit serve` and `evalkit worker`, listen only to the queues in
  `EVALKIT_QUEUES` (`evalkit.jobs.app`), so they leave the package's jobs
  waiting for its worker.
- **CLI:** `evalkit db downgrade --config config.yaml --revision <revision>`
  undoes schema migrations down to a revision, for example `0025`, or
  `billing@base` to remove the branch of a package before it is uninstalled.
  It drops the tables and columns those migrations added, with their data.

### Improvements

- **Evaluators:** The judge calls its model through LiteLLM, so it works with
  OpenAI, Anthropic, Gemini, OpenRouter, Azure or a LiteLLM proxy, and no
  longer fails with a 400 on OpenAI's gpt-5 and gpt-4.1 models. Each LLM
  provider has an API type (`evalkit llm-providers create … --api-type`,
  default `openai`); the judge model is sent to it as it is. A provider with
  no stored key gets the placeholder key `none`. `litellm` is a new
  dependency; the CLI and server set `LITELLM_LOCAL_MODEL_COST_MAP=True` so
  it uses its bundled cost map, and `LITELLM_MODE=PRODUCTION` so it reads no
  `.env` file. The judge makes one request per call (no retries), does not
  follow redirects, and a refused call's error gives the endpoint's status and
  message.
- **Evaluators:** `evalkit judge-default set --param key=value` passes
  sampling parameters such as `temperature` to the judge; a value of the wrong
  type answers 422. A judge you bring takes `--judge-api-type`, and none of
  the default judge's effort, max tokens or parameters.
- **Web UI:** The LLM provider form has presets and an API type. The default
  judge form takes effort, max tokens and parameters.
- **Web UI:** Jumping to a step in a run's trajectory, from a prompt, an error
  or a sidebar section, now outlines the whole step for a moment and
  stops with the step's header in view. The highlight used to show only in the
  margin left of the step, and the filter bar covered the header.
- **Web UI:** The agent, evaluator, LLM provider and workspace forms show
  their errors above the Cancel and Save buttons, where they stay in view
  while the fields scroll. They used to sit under the last field.
- **Server:** A replaced attempt of a resumed experiment run stays an eval
  run. The Runs page used to list it under app runs.
- **Web UI:** A visitor whose browser holds no sign-in sees the landing page,
  the docs and public pages straight away, and a link to any other page goes
  straight to sign-in. The web UI no longer shows "Checking session…" or calls
  `/api/auth/providers` and `/api/auth/me` first; it still checks with the
  server when the browser holds a sign-in.
- **Web UI:** While it checks a stored sign-in, the web UI shows a loader with
  the evalkit logo and a short line in place of a blank page with
  "Checking session…". If the check fails, it says so under the logo, with
  the error and a Retry button, in place of the raw error at the top left.
- **Review:** A case removed from a promotion source by a whole-dataset sync is
  now removed from the promotion target too, and so is a case whose promoted
  version gets changes requested in the source. Before, the target kept the
  approved copy until a newer version was approved. A case that comes back to
  the source, at a version whose latest review decision is an approval, is
  promoted again on that sync, under the reviewer who approved it, so
  reverting a deletion restores the target. A case the target can't take, for
  example because an overlay dataset is missing there, stays out and is listed
  in `not_promoted`; the sync still succeeds. The target's sync row records
  `removed`, `removal_reason` and, for a review decision, its `event_id`.
  `evalkit sync` and `evalkit review request-changes` print `removed from
  <target>: <case ids>`; the sync report carries `removed_from` and
  `promoted_to`. Approving a case that a sync removed at the same moment now
  answers 409 instead of promoting it.
- **CLI:** `evalkit sync` of a whole dataset names the cases it removed
  (`removed` in the `POST /api/sync` report and on the sync row). A sync of one
  folder names the cases that are no longer under that folder (`missing`, new
  `under` query parameter) and gives the whole-dataset sync command that
  removes or moves them. The source column of a dataset's cases now shows the
  file's path inside the dataset (`tax/case.yaml`), not just its name. Cases
  synced before keep the old value, and the folder message misses them, until
  the next sync of the whole dataset; in a promotion target, until a new
  version of the case is promoted.
- **Sign-in:** When the identity provider doesn't let the CLI use the device
  authorization grant, `evalkit login --no-browser` now says so and names the
  machine client variables (`EVALKIT_SERVER_URL`, `EVALKIT_OIDC_CLIENT_ID`,
  `EVALKIT_OIDC_CLIENT_SECRET`) as the way in from a machine without a
  browser. That covers a provider with no device endpoint and one that
  answers `unauthorized_client` or `unsupported_grant_type`, which before
  ended in a bare HTTP error. The getting-started skill tells a coding agent
  in a remote sandbox to have the developer set those variables when that
  happens.

### Fixes

- **Tracing:** Fixed saving a Phoenix agent with a trace filter, and every
  import for it, timing out on a large Phoenix project (502 `trace source ...
  did not answer`). The check of the filter asked Phoenix to run it over the
  whole project; it now asks for the last hour only.

- **Server:** Fixed `POST /api/agents` answering 500 when an agent, evaluator,
  trace source or LLM provider URL had no host (`https:/host`) or a port
  above 65535. Saving such a URL now answers 400 in every workspace, and so
  does a scheme other than http or https (`ftp://...` used to pass without
  `allow_private_endpoints: true`). A trace source or LLM provider already
  saved with such a URL makes agent edits and experiment starts answer 400,
  naming the command an admin runs to fix it. Starting, resuming or
  re-scoring an experiment now also checks the shared remote evaluators its
  cases name against the private-address rule.

## 0.9.0

_Released 2026-11-25._ Datasets carry a README and metadata, packages that
extend evalkit can add their own evaluators and datasets, and LangChain tool
calls traced through Langfuse now show up in trajectories.

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.9.0;
  a 0.8 CLI refuses every other command against it.
- **Server:** Run `evalkit db upgrade` before the server starts (migrations
  0021, 0022 and 0023).
- **Datasets:** `evalkit sync` of a whole dataset folder now uploads the
  `README.md` at its root. The file must be UTF-8, and a leading `---` block
  must be YAML frontmatter that passes `evalkit lint`, or the sync is refused.
  Check existing `README.md` files before you sync.

### Features

- **Datasets:** A dataset can carry a README and metadata. Put a `README.md`
  at the root of the dataset folder: its YAML frontmatter is the metadata
  (`description`, `license`, `attribution`, `links`, and any other key with a
  text value) and the rest is the README. `evalkit sync` of the whole dataset
  mirrors the file, so deleting it clears both; a sync of one folder or file
  leaves it alone. The dataset page shows the metadata and a README tab,
  `evalkit datasets list` shows the description and `evalkit datasets show`
  prints both. A dataset filled by promotion takes them from the dataset the
  case came from.
- **Extending evalkit:** A package built on evalkit can register evaluators
  with `create_app(extension_evaluators=...)`. Cases name them under
  `evaluators.custom`, and one that sets `uses_judge` gets the experiment's
  judge. The server scores them for every run, local and SDK runs included,
  and `evalkit evaluate` re-scores the same way. With a judge you bring
  yourself (`--judge-base-url`), an experiment whose cases use a judge-using
  one is refused before any agent runs. Such a package can also write
  datasets with `import_cases` and the sync source `extension`, with their
  own README and metadata. Users can't change those datasets: `evalkit sync`
  and promotion into them are refused, and case review does not apply. A nav
  item of such a package can set `section` to sit under Evaluate or Observe
  in the sidebar.

### Improvements

- **Lint:** The error `E-JARGON` is now the warning `W-JARGON`. Case text
  that looks like agent internals (an `mcp__` prefix, a `__dunder__` token, a
  `snake_case(` call) is still reported by `evalkit lint` and `evalkit sync`,
  but no longer stops a sync, since questions about code or maths contain
  such text.
- **Server:** Revoking an agent token (Settings › API keys, `evalkit tokens
  revoke`, `DELETE /api/tokens/{id}`) and archiving an agent keep the
  token's row and record when and by whom it was revoked, instead of
  deleting it. The token is refused with 401 and drops off the list as
  before.
- **Tracing:** The `gen_ai` and `openai` message formats read tool calls in
  LangChain's shape (`{id, name, args}`) as well as OpenAI's, and `gen_ai`
  reads `tool_calls`, `tool_call_id` and a `content` list of text parts on
  messages without `parts`. Agents traced with Langfuse's LangChain callback
  now get their tool calls in trajectories, whether their spans reach the
  collector or are imported with the `langfuse` preset.

### Fixes

- **SDK:** Fixed `run_experiment` failing with a raw 401 from `/api/auth/me`
  when `EVALKIT_SERVER_URL` is set without `EVALKIT_TOKEN`. The CLI and the
  SDK now use your `evalkit login` when it is for the same server. For any
  other server, `run_experiment`, `evaluate_experiment` and CLI commands that
  need a signed-in user stop before their first call with an error that
  names `EVALKIT_TOKEN` and `evalkit login --url <url>`.
- **Sign-in:** Fixed the server refusing tokens signed with a newly rotated
  IdP key, with 401, for up to a minute after its host booted.
- **Tracing:** Fixed `/api/otel/v1/traces` answering 400 to OTLP/JSON
  batches that use the standard string enum names (`SPAN_KIND_*`,
  `STATUS_CODE_*`).

## 0.8.0

_Released 2026-11-17._ Trace imports always read the agent's own trace
settings, Phoenix agents take a trace filter, and range imports wait out a
trace store's rate limits instead of failing.

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.8.0;
  a 0.7 CLI refuses every other command against it.
- **Tracing:** `evalkit traces import` no longer takes `--source`,
  `--project` or `--trace-filter`, and `POST /api/agents/{agent}/imports`
  and `/sessions/import` answer 422 to a request with `source`, `project` or
  `trace_filter`. Drop them from scripts. To import from another store or
  project, change the agent's settings first.

### Features

- **Tracing:** Phoenix agents take a trace filter: a Phoenix trace filter
  expression (Phoenix 20.12.0 or later), sent as the `filter` of Phoenix's
  trace list. Saving the agent sends the filter to the trace store once, so
  one the store can't read, or any filter against an older Phoenix, is
  refused with 400.

### Improvements

- **Tracing:** Imports always read the agent's trace source, project and
  trace filter. The agent page's Import tab shows the agent's settings
  instead of a source picker. An agent with no trace source gets 400 with
  how to set one.
- **Tracing:** A range import that the trace store rate-limits (429 Too Many
  Requests) waits as long as the store's `Retry-After` asks, keeps its lease
  and goes on from where it stopped. It fails only after 10 minutes of rate
  limits with no new traces written, with an error that says so;
  **Continue** resumes it.

### Fixes

- **Web UI:** Fixed imports from the agent page's Import tab ignoring the
  agent's trace filter and reading the whole project (since 0.7.0).

## 0.7.0

_Released 2026-11-16._ Langfuse joins Phoenix as a trace source, an agent can
name the trace store's own query for its traces, and two evalkit processes can
share one SSO login.

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.7.0;
  a 0.6 CLI refuses every other command against it.
- **Server:** Run `evalkit db upgrade` before the server starts. Migration
  `0020` allows the `langfuse` trace source provider and adds
  `trace_imports.trace_filter`.

### Features

- **Tracing:** Langfuse is a trace source, for imports and for experiments
  that read the agent's own store: `evalkit trace-sources create NAME
  --provider langfuse`, with the public key and secret key joined by a colon
  in `--api-key-env` (a key in any other shape gets a 422). Needs Langfuse
  Cloud or self-hosted Langfuse v4.59.0 or later. A new `langfuse` mapping
  preset reads what evalkit imports from Langfuse.
- **Tracing:** An agent's settings take `trace_filter`, the trace store's own
  query for its traces: `--trace-filter` on `evalkit agents create`,
  `agents edit` and `traces import`, and Trace filter in the agent form.
  Langfuse takes a JSON array in its filter format; Phoenix refuses a filter
  for now. A range import keeps the filter it started with.

### Improvements

- **Tracing:** Span mapping rules take `path`, a dotted path into a JSON
  value (for example `args.0`), and `tokens.buckets`, which sums token counts
  from a JSON object of separate buckets such as Langfuse's `usage_details`.
  The `gen_ai` and `openai` formats read one message object as a list of
  one, and `gen_ai` messages take a plain `content` string.
- **Tracing:** Imports report percent completed in a new `progress` field,
  shown in the CLI; a failed import says how many traces came in. Range
  imports from Langfuse walk from `until` back to `since`, newest first.
- **Server:** `POST /api/experiments/{id}/resume` checks the agent's trace
  source and project, as starting an experiment does. A session import that
  sets `trace_filter` needs write access to the agent.
- **CLI:** `evalkit update` refreshes the installed skills in
  `.agents/skills` and `.claude/skills` even when the CLI is already current
  or when it updates a project virtualenv.

### Fixes

- **CLI, SDK:** Fixed `your login has expired` stopping a run when two
  evalkit processes share one SSO login, such as two experiments at once.
  Each process now refreshes the login under a lock on
  `~/.evalkit/config.toml.lock` and uses tokens another process already
  refreshed. Adds the `filelock` dependency.

## 0.6.0

_Released 2026-11-13._ Experiments can take trajectories from the agent's own
trace store, scorecards show errored runs, and evalkit is easier to start
with: `evalkit.yaml` is optional, the span mapping presets ship in the
package and the quickstart is a short tutorial.

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.6.0;
  a 0.5 CLI refuses every other command against it.
- **Server:** Run `evalkit db upgrade` before the server starts. Migration
  `0019` adds `agent_runs.trajectory_note`.
- **Packaging:** The `otel` extra is gone, so drop `[otel]` from your
  `evalkit-py` pins. The OpenTelemetry SDK and the OTLP HTTP exporter are now
  base dependencies; pip and uv warn about the unknown extra.
- **CLI:** `evalkit login` without `--url` logs in to hosted evalkit
  (`https://evalkit.inferedge.com`) instead of asking for a server URL. On a
  self-hosted server, pass `--url <url>`.
- **CLI, SDK:** The `env:` references in `evalkit.yaml` and
  `evalkit run --judge-api-key-env` read only the environment, not a `.env`
  file. Export the variables in your shell. `evalkit serve` still reads the
  `.env` beside `config.yaml`.
- **Extending evalkit:** `UiExtensions` has two new required fields,
  `publicRoutes` and `landingPage` (or `null`), so a package's
  `ui/src/extensions/index.tsx` must set both. Signed-out pages have no
  evalkit bar, so a landing page or public route draws its own header and
  way home.

### Features

- **Tracing:** Experiments can take trajectories from the agent's own trace
  store. Set `--trace-source` and `--project` on an OTel agent
  (`evalkit agents create` or `edit`, or the agent form), and SDK runs and
  harness runs import each run's session from that store, with no
  `tracing.register` and no agent token. New flags `--import-settle`,
  `--import-wait` and `--clear-trace-source`; `evalkit traces import` takes
  the agent's source and project when `--source` and `--project` are left out.
- **Web UI:** Every scorecard shows errored runs: runs that ended without
  completing with an answer get no score, and a case is errored or partly
  errored. The counts show above the bucket cards, on each bucket card, on
  the compare page and in the experiments list, and `evalkit summary`,
  `evalkit status`, `evalkit experiments list` and the SDK's scorecard print
  them. `GET /api/experiments/{id}/scorecard` has new fields for them.
- **Web UI:** `evalkit runs list` and the Runs page show a status and a
  duration for every run, OTel sessions included. The run list API has a new
  field `duration_ms`.
- **CLI, SDK:** Commands and SDK calls that show, create or change an
  experiment, dataset, case, agent or agent run end with `link: <url>`, its
  page in the web UI. `RunSummary` has a new `url` field, and
  `evalkit runs list --json` adds `url` to each run.
- **CLI:** `evalkit.yaml` is optional. Without it, cases are read from
  `evalkit/cases/` and fixtures from `evalkit/fixtures/`, so `evalkit sync`,
  `evalkit run` and `run_experiment` work with only
  `evalkit/cases/<dataset>/` on disk. A file that leaves out `cases` or
  `fixtures` gets the same defaults.
- **Tracing:** The span mapping presets ship in the package. `--mapping` on
  `evalkit agents create` and `edit`, and `evalkit traces mapping push`, take
  a preset name (`openinference`, `gen_ai`, `langchain` and the rest) or a
  file path. The new `evalkit traces mapping presets [NAME]` lists the
  presets or prints one as JSON.
- **Web UI:** The new-agent and edit-agent forms have a preset picker above
  "Span mapping" that fills the field with the preset's JSON, with Undo when
  it replaces your text. `GET /api/mapping-presets` returns the presets.
- **Sign-in:** New setting `auth.oidc.cli_client_id` gives `evalkit login`
  its own OAuth client, for identity providers that skip the approval step
  for the web client. Unset, it defaults to `client_id`. People need
  `evalkit update` before an operator removes the web client's loopback
  redirect.
- **Extending evalkit:** A package can add pages for signed-out visitors
  (`publicRoutes`) and a page for `/` (`landingPage`), link to sign-in with
  `SignInLink`, and pass `prompt` (such as `prompt=create`) through
  `/login?prompt=<value>`. `useOptionalMe`, `useTheme`, `Lockup` and
  `/favicon.svg` are stable names.
- **Extending evalkit:** New setting `auth.oidc.ui_resources` lists other
  APIs the web UI signs in for, and a package's pages get a token for one
  with `getApiToken(resource)`. It needs `authorize_params.resource`; the
  server refuses to start without it.
- **Docs:** A new `getting-started` skill walks a coding agent through the
  quickstart in the developer's agent project, and the SDK reference is a
  page in the web UI's docs. `evalkit skills install` copies both.

### Improvements

- **Docs:** The Quickstart is a short tutorial for hosted evalkit: connect an
  agent through Phoenix or by sending traces, mine cases from its runs, run a
  baseline and let the eval-driven-development skill improve the agent. The
  rest moved to the new page Beyond the quickstart. The Install page installs
  `evalkit-py` into the agent's own project.
- **Docs:** The docs site uses the web UI's colours, fonts and layout, and
  the docs gain tabs, row anchors and images, in the web UI and on the site.
- **Web UI:** A new logo, a `/e` mark beside "evalkit", in the sidebar, on
  the sign-in card, on the docs page, as the favicon and on the docs site.
- **Web UI:** Signed-out pages have no evalkit bar. The docs page has its own
  header with the logo, the theme switch and Sign in. The sign-in page has a
  footer with Docs, GitHub and the server's version, and uses the theme last
  chosen in that browser.
- **Web UI:** Questions, answers, trajectories, workspace files and the docs
  share one Markdown look, with syntax highlighting and a copy button on code
  blocks, tables that scroll sideways and links that open in a new tab.
- **Web UI:** With single sign-on, the web UI gives up on the identity
  provider after 10 seconds at sign-in and refresh instead of hanging.
- **Sign-in:** With `auth.password_login: none`, evalkit makes no password
  accounts: `evalkit users add <name>` with a password and
  `evalkit users set-password` answer 400, and the web UI has no Users page.
  Machine users are added as before.
- **Sign-in:** With `auth.oidc.admin_claim` set, `evalkit users promote`
  answers 400 for a person bound to the identity provider, since their next
  sign-in sets admin from the claim. `evalkit users demote` still works.
- **Evaluators:** Which runs are scored follows the run's status and answer,
  not its error text. A `completed` run with an answer and a non-fatal error
  is now scored, and a run that did not complete with an answer is no longer
  scored on an empty answer. `evalkit evaluate <id>` scores the runs of an
  earlier experiment that were left out.
- **Tracing:** A run whose trajectory is partial or unavailable, or whose
  mapping read no LLM or tool steps, says why: in the experiment's runs, on
  the run page, in `RunSummary.trajectory_note` and on the progress line. A
  session that holds only evalkit's `evalkit.run` span is `unavailable`.
- **SDK:** An SDK run with no tracer provider whose task neither takes
  `metadata` nor returns a session id fails at once with a message naming
  the fix.
- **CLI:** `evalkit skills install` without `--target` writes to both
  `.agents/skills/` and `.claude/skills/`. It skips a folder with an evalkit
  skill's name that it did not install, names it and exits 1; `evalkit update`
  refreshes both folders.
- **CLI:** A sync always looks in the fixtures directory for bytes the server
  does not hold, and fails naming the file it looked for. It refuses cases or
  fixtures inside an `evalkit` folder holding an `__init__.py`, which would
  hide the installed package. `cases:` or `fixtures:` set to an empty value
  fails to load; leave the key out.

### Fixes

- **CLI:** Fixed every `evalkit` command crashing with
  `No module named 'bcrypt'` in a project that has uvicorn and SQLAlchemy
  but not the server extra. The server commands now say to install
  `evalkit-py[server]`.
- **Tracing:** Fixed Phoenix imports seeing no LLM or tool spans with the
  `openinference` mapping when Phoenix returns `openinference.span.kind`
  only in its `span_kind` field.
- **Tracing:** Fixed a span upsert moving `received_at` on an unchanged span
  and an empty session id replacing a stored one.

## 0.5.0

_Released 2026-11-11._ A redesigned web UI, sign-in through your identity
provider alone, and finer control over which private addresses a server may
call.

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.5.0;
  a 0.4 CLI refuses every other command against it.
- **Server:** `GET /api/meta` no longer returns `accent_color`; read it from
  the new public `GET /api/appearance`.
- **Extending evalkit:** `UiExtensions` drops `moreNav` and `adminNav`; move
  those pages to `accountSettings` (everyone) or `organizationSettings`
  (admins), named in lowercase letters, digits and dashes, and not
  `workspace`, `users`, `workspaces`, `trace-sources` or `llm-providers`
  (evalkit drops a page whose name breaks this or is already taken).
- **Extending evalkit:** evalkit's CSS classes for buttons, badges, inputs,
  cards, tabs, form rows, checkboxes and loading placeholders (`btn`, `chip`,
  `input`, `card`, `card-head`, `tab-button`, `form-row`, `form-label`,
  `check`, `skeleton`) are gone, so a page that uses them moves to the shadcn
  components. Dark mode is the `dark` class on `<html>` instead of
  `data-theme="dark"`.

### Features

- **Sign-in:** `auth.password_login: none` sends a signed-out visitor
  straight to your identity provider, refuses every password and needs no
  `EVALKIT_ADMIN_PASSWORD`. It requires `auth.oidc.admin_claim`, so the
  provider says who is an admin, and signing out stops every tab at
  **Sign in again** rather than signing you straight back in.
- **Server:** `trusted_endpoints` lists `http` or `https` origins that every
  private-address check lets through, for a service every tenant may reach,
  such as an in-cluster LLM gateway that checks its own credentials.
- **Web UI:** A Workspaces page (Settings › Organization) lists every
  workspace with its member count and promotion link, and admins create
  shared workspaces there. `GET /api/workspaces` returns `members`.
- **Extending evalkit:** A package serving evalkit can decide the
  private-address rule per request, for example per tenant, by replacing
  `get_allow_private_endpoints` from `evalkit.api.deps`.

### Improvements

- **Web UI:** A new design: a left sidebar that collapses to icons (⌘B) and
  opens as a sheet on a phone, Roboto at 14px in new light and dark colours,
  and new buttons, forms, dialogs and icons. Every page is laid out again,
  with loading placeholders shaped like what loads, empty pages that say what
  to run, and errors shown where the data failed.
- **Web UI:** One Settings area, opened from the account menu, holds the
  current workspace's settings and, for admins, Users, Workspaces, Trace
  sources and LLM providers. Old URLs redirect.
- **Web UI:** Tables let you resize, reorder, sort and hide columns and
  filter text columns, and each table remembers its layout in the browser.
  Layouts saved before 0.5.0 are dropped once.
- **Web UI:** A page you come back to shows its last data at once and
  refreshes in the background, and a save, archive or comment shows without
  a reload.
- **Web UI:** A deploy's `server.accent_color` draws a strip along the top of
  every page, sign-in included, instead of recolouring buttons and links.
- **Web UI:** The reviews queue you picked is in the URL
  (`/reviews?view=all`), so Back from a case returns to it.
- **Sign-in:** A first SSO sign-in whose name another SSO user, an archived
  account or a workspace already has gets the next free number (`ann1`,
  `ann2`) instead of a 409. A name held by an active password account not yet
  linked to SSO still gets the 409, which names the subject for
  `evalkit users bind`.
- **Sign-in:** Usernames match in any case: `evalkit users add Bob` creates
  `bob`, and the password login and the user and member commands accept
  `Bob`.

### Fixes

- **Sign-in:** Fixed a first SSO sign-in refusing anyone whose email or
  `preferred_username` has a `+` or another character outside lowercase
  letters, digits, `.`, `_` and `-`. Usernames now take any character except
  whitespace, `@`, `/`, `\`, `?`, `#` and `%`, and can't be just `.` or `..`.
- **Sign-in:** Fixed a signed-out visitor or an expired password session
  getting an error instead of the login page while the identity provider is
  unreachable, so an admin can still sign in with a password.
- **CLI:** Fixed `evalkit lint` and `evalkit sync` refusing a case file with
  top-level `x-` keys (such as `x-shared`, to hold YAML anchors), broken in
  0.4.0. The server parses these files, so the fix needs a 0.5.0 server.
- **Web UI:** Fixed a file on a run's Workspace tab failing to load with no
  reason, or just `Error`: it shows the server's message, or `HTTP <status>`.
  The run file endpoints answer 502 `harness unreachable` instead of a
  plain-text 500 when the harness is down.
- **Web UI:** Fixed an API error with no message, such as a proxy's 502
  page, showing as an empty error; it shows `HTTP <status>`.
- **Web UI:** Fixed a score named like a JavaScript object property (such as
  `constructor`) breaking the page that shows its ⓘ.
- **Web UI:** Fixed GHSA-238p-pmpm-9mq7 (KaTeX below 0.18.2 reads polluted
  object prototypes) by using KaTeX 0.19.1 throughout.
- **Extending evalkit:** Fixed trace import checking private addresses
  against the server's own config instead of a package's replaced
  `get_config`.

## 0.4.0

_Released 2026-11-07._ Single sign-on through any OIDC identity provider,
judge-using evaluators scored on the server, packages that extend evalkit,
and an Apache-2.0 licence (was AGPL-3.0).

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.4.0;
  a 0.3 CLI refuses every other command against it.
- **Server:** Stop the old server, then run `evalkit db upgrade` before
  starting the new one. One migration fails if the default judge's base URL
  matches no LLM provider: register one or clear the default judge first.
- **Server:** Each server now opens up to 30 database connections
  (`db.pool_size` 20 plus `db.max_overflow` 10). Keep that times your
  replicas well under Postgres `max_connections`, or lower them in
  `config.yaml`.
- **Server:** The server config no longer takes `mcp.oauth`; a config that
  has it fails to load. Configure `auth.oidc` instead.
- **Server:** Trace sources are checked against private addresses like LLM
  providers. Without `allow_private_endpoints: true`, a source on a private
  address stops importing until an admin points it at a public one.
- **Server:** A proxy in front of the server must let
  `POST /api/experiment-runs/<id>/server-evaluations/<name>` run for
  minutes; the CLI and SDK wait up to 900 s
  (`EVALKIT_SERVER_EVALUATOR_TIMEOUT`).
- **Server:** A harness that declares `run_listing` names the tenant
  `org_id` instead of `client_id`, in the `GET /runs` filter and on each
  run. The run browser's filter and the MCP `find_runs` tool say `org_id`
  too.
- **Evaluators:** The default judge is set by provider name: `GET`, `PUT`
  and `PATCH /api/judge-default` use `provider`, and a `base_url` judge is
  refused there and on server runs.
- **Evaluators:** `evalkit judge-default set --concurrency` is gone and
  `Judge(concurrency=...)` is ignored; set `evaluation_concurrency` instead.
- **SDK:** `evalkit.yaml` no longer takes `credentials.llm_providers` (or
  `credentials.judges`); a file that has it fails to load. Pass the judge key
  with `--judge-api-key-env` or `Judge(api_key=...)`.
- **SDK:** "Split" is "tag" everywhere: `run_experiment(split="x")` is
  `run_experiment(tags=["x"])`, the API's `selection` takes `tags` (a request
  with `tag` is refused), and `GET /api/datasets/{ref}/splits` is
  `GET /api/datasets/{ref}/tags`.
- **SDK:** Code that embeds `evalkit.sdk` installs `httpx2` instead of
  `httpx`, and `SyncApi` and `AsyncApi` take an `httpx2.Auth`
  (`evalkit.client.oidc.static_auth(token)` wraps a token).
- **CLI:** `evalkit run finance/<name>` no longer falls back to a tag when
  `<name>` is not a folder or file of the dataset: pass `--tag <name>`.
- **CLI:** `evalkit traces mapping push --activate` is gone, and so is the
  `activate` query parameter on `PUT /api/agents/{agent}/mappings/draft`:
  push the draft, then run `evalkit traces mapping activate <agent>
  <version>`.
- **CLI:** A case file with `cases:` or `overlays:` refuses any other
  top-level key besides `defaults`, where it used to ignore it (a typo such
  as `defualts:` dropped your defaults silently), and both must be lists.
- **Tracing:** `tracing.register`, `tracing.exporter` and
  `tracing.processor` need `EVALKIT_OTEL_TOKEN` (an agent token); they no
  longer fall back to a login token.
- **Tracing:** Sibling agents that hand over without a tool call (CrewAI
  sequential tasks, say) now make one trajectory; list them in the mapping's
  `subagent_spans` to keep them apart.
- **Packaging:** Only releases are published to PyPI; get a `develop` build
  (`X.Y.Z.devN`) from the workflow artifact or the GHCR image.
- **Extending evalkit:** `create_app` no longer takes `mcp_jwt_verifier`;
  `/mcp` verifies tokens with the `auth.oidc` settings.

### Features

- **Sign-in:** Single sign-on through any OIDC identity provider that
  issues JWT access tokens (`auth.oidc`): the web UI offers "Continue with
  <provider>", `evalkit login` opens the browser (or uses the device flow
  with `--no-browser`), and the first sign-in creates the user.
  `auth.password_login` (`admin` or `all`) decides who may still use a
  password.
- **Sign-in:** CI signs in as a machine client with `EVALKIT_OIDC_CLIENT_ID`
  and `EVALKIT_OIDC_CLIENT_SECRET`; an admin adds it with
  `evalkit users add <name> --subject <sub>`, and `evalkit users bind` links
  an existing user to an identity.
- **Sign-in:** `auth.oidc.admin_claim` lets the identity provider grant and
  revoke evalkit admin at each sign-in, and `auth.oidc.required_scopes`
  refuses access tokens that lack a scope.
- **Evaluators:** Local and SDK runs score the judge-using built-ins
  (`answer_rubrics`, `presentation_judge`, `trajectory_rubrics`) on the
  server with its LLM provider, so they need no judge key; each score
  records where it ran. To bring your own judge, pass `--judge-base-url` and
  `--judge-api-key-env`, or `Judge(base_url=..., api_key=...)`.
- **Extending evalkit:** Another package can serve evalkit with API routes
  of its own (`app.include_router()` after `create_app`, behind sign-in with
  `SIGNED_IN`) and UI pages of its own (`ui/src/extensions/`), and can split
  the data by organisation with `create_app(resolve_tenant=...)`, an async
  function that returns the tenant id or `None` to refuse the request. See
  "Extending evalkit" in `AGENTS.md`.
- **CLI:** `evalkit run --tag` takes several tags and runs the cases
  carrying any of them; the run dialog's Tags is a multi-select, and an
  experiment's case table filters by tag.
- **CLI:** `evalkit traces mapping activate <agent> <version>` makes a
  pushed draft live, or rolls back to an older version.
- **CLI:** New commands `evalkit experiments list` and
  `evalkit datasets show <dataset>`: the first filters by `--agent`,
  `--dataset` and `--limit`; the second prints a dataset's last sync, case
  counts per review state and tags.
- **Review:** `evalkit review approve` takes several cases or
  `--all-waiting`, `evalkit review queue finance@dev` lists one dataset's
  cases, and `evalkit review resolve <comment-id>` needs only the comment id.
- **Web UI:** Datasets in a personal workspace have Run experiment too; set
  the options and copy the `evalkit run` command it builds.
- **SDK:** A code-driven agent can set its own input schema with
  `evalkit agents create|edit <name> --input-schema schema.json`.
- **Docs:** New pages: Framework mappings (a ready-to-use span mapping for
  ten agent frameworks), Server config (every key and its default), Case
  schema, and CI sync (lint cases on PRs, sync on merge). Docs pages in the
  web UI need no sign-in.

### Improvements

- **CLI:** `evalkit summary <id> --baseline <id>` shows the change in every
  bucket, evaluator and gauge, and lists improved, regressed, new and
  removed cases. Its failing cases include any case where one evaluator
  scored below 0.80.
- **Tracing:** Trajectories built from OTel spans fit more agent shapes:
  subagents only where a tool started them, a user step for every message in
  a chat, and mapping rules `rekind_spans`, `main_agent` and
  `subagent_spans`. `evalkit traces check` and the SDK dry run warn when a
  trajectory looks wrong: no answer span, LLM spans that lost attributes,
  tool spans without tool calls, messages with an unknown role.
- **Evaluators:** Scoring runs at most 16 runs at once; change it with
  `--evaluation-concurrency` on `evalkit run` and `evalkit evaluate`, in the
  SDK, or in the run dialog. Server runs take `runner.evaluation_concurrency`
  from the server config.
- **CLI:** `evalkit lint` errors name the file, the case and the valid keys,
  say where a misplaced evaluator belongs, and cover every broken case in a
  file. `evalkit lint --offline` reports them as findings instead of a
  traceback.
- **Review:** The review queue names the author a case went back to,
  `evalkit sync` says edited cases are back in review, `review request`
  skips cases already waiting on that reviewer, and a promoted case's
  changelog includes its history from the source workspace.
- **CLI:** `evalkit datasets list` and `evalkit review queue` take
  `--workspace`, and `evalkit workspaces list` shows promotion links.
- **CLI:** `evalkit init-server --port` sets the server's port, and
  `evalkit serve` defaults to the port in `server.base_url`.
- **Packaging:** evalkit runs on Python 3.12 as well as 3.13.
- **Server:** A page path returns the web UI only to a browser
  (`Accept: text/html`); other clients get 404.
- **Docs:** The docs site root serves the latest release's pages directly,
  and the Install page covers running the CLI inside a uv project and
  installing the skills.

### Fixes

- **Evaluators:** Fixed scoring an experiment of more than about 40 runs
  failing with 500s: each scoring request uses one database connection, and
  a server out of connections answers 503 with `Retry-After`, which the CLI
  and SDK retry.
- **Evaluators:** Fixed a re-score treating an evaluator that errored after
  an earlier success as done; it retries it.
- **Evaluators:** Fixed an evaluator that raised an exception without a
  message recording an empty error; it records the exception type, such as
  `ReadTimeout`.
- **Tracing:** Fixed Google ADK, Gemini and LangChain-style traces losing
  the model's messages and tool calls (roles such as `model`, `ai` and
  `human`), which made tool evaluators score 0.
- **Tracing:** Fixed an agent behind FastAPI or another instrumented HTTP
  server losing its spans when the server's request span is the trace root,
  once the session id is on the agent's own turn span.
- **CLI:** Fixed `evalkit runs pull` failing the whole batch with a 500 when
  one run's trajectory is missing from the blob store; that run gets a
  `pull_error` and the others are pulled. Every `run.json` has a
  `started_at` field, `null` when the harness gives no creation time.
- **CLI:** Fixed `evalkit lint --agent` failing with an `AssertionError` on a
  code-driven agent.
- **Server:** Fixed a malformed URL in an agent, evaluator, LLM provider or
  trace source answering a server error instead of 400 when
  `allow_private_endpoints` is off.
- **Server:** Fixed an MCP client probing `/.well-known/` on a server
  without SSO getting the web UI's page.

## 0.3.0

_Released 2026-10-30._ evalkit is on PyPI as `evalkit-py`, a server is one
`pip install` away, and API keys live in the database.

### Before you upgrade

- **CLI:** A CLI older than 0.3.0 can't update itself: run
  `uv tool install --reinstall "evalkit-py==<version>"` once, with the
  version `curl <server>/api/cli` prints. A project with a vendored wheel
  moves once: `uv remove evalkit && uv add "evalkit-py[otel]==<version>"`.
- **Server:** Remove `credentials:` and `judge_default:` from the server
  config; a server that still has them refuses to start and prints the
  commands that set the same values. Start it, then run those commands with
  each key in your shell.
- **Server:** Run `evalkit db upgrade` for migration 0013.
- **Server:** Shared agent, evaluator and LLM provider URLs on a private,
  loopback or link-local address are refused. Set
  `allow_private_endpoints: true` when they run in the same cluster or on
  `host.docker.internal`.
- **Server:** Server runs, resumes and re-evaluations judge only with a
  registered LLM provider; another base URL is refused with 400. Register
  one with `evalkit llm-providers create`.
- **Server:** The server no longer serves its own wheel:
  `/api/cli/wheel`, `/api/cli/simple` and `/api/cli/files/...` are gone,
  `GET /api/cli` returns only `version` and `package`, `EVALKIT_WHEEL_DIR`
  is ignored and `evalkit update --vendor` is removed.
- **SDK:** In `evalkit.yaml`, `credentials.judges` is now
  `credentials.llm_providers`.
- **CLI:** `evalkit trace-sources rekey` is now `evalkit db rekey`, and
  re-encrypts every stored key.

### Features

- **Packaging:** evalkit is on PyPI as `evalkit-py` (the command and module
  are still `evalkit`). `evalkit update` installs the server's version and
  moves an `evalkit-py==...` pin in `./pyproject.toml`.
- **Server:** `pip install "evalkit-py[server]"` installs a working server,
  web UI included, and `evalkit init-server` sets one up against a Postgres
  you already run: it creates the database, writes `config.yaml` and `.env`,
  migrates, and registers your LLM as the default judge.
- **Server:** API keys and the default judge are stored in the database, so
  adding an agent, evaluator or LLM provider needs no restart; keys are
  encrypted and never returned. Set keys with `--api-key-env` on
  `evalkit agents` and `evalkit evaluators`, providers with
  `evalkit llm-providers`, and the judge with `evalkit judge-default set`.
- **Server:** The server reports errors to Sentry when the config has a
  `sentry:` block.
- **Docs:** The docs and an SDK API reference are published at
  https://inferedge-ai.github.io/evalkit/, one version per release plus
  `dev`.
- **CLI:** New `evalkit evaluators show` and `evalkit evaluators restore`;
  the web UI can edit an evaluator and restore an archived one.

### Improvements

- **Server:** Writers of a shared workspace can set an agent's harness URL
  and an evaluator's endpoint, not only admins. Changing a URL drops the
  stored key unless the same call sets a new one.
- **Server:** A server run whose agent, evaluator or provider has no key
  calls without one and lists `warnings`, instead of failing with 400.
- **Server:** `evalkit serve` and `evalkit db upgrade` read a `.env` beside
  `config.yaml`; variables already in the environment win.

## 0.2.0

_Released 2026-10-27._ Review no longer decides which cases run, and
experiment lists show only the scores they have.

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.2.0;
  a 0.1 CLI refuses every other command against it.
- **CLI:** `--include-drafts` and `include_drafts=` are removed; drop them
  from scripts and CI, or the command fails.
- **Review:** The Draft review state is now Unreviewed: `unreviewed` in the
  API and `evalkit datasets list --state`, and the sync report's
  `review.now_draft` is `review.now_unreviewed`.

### Improvements

- **Review:** `evalkit run`, `run_experiment` and the run dialog run every
  selected case of a shared dataset, whatever its review state; review
  decides what gets promoted.
- **CLI:** `evalkit lint <dir>` checks fixture keys like `--offline` does,
  so CI can drop its separate offline lint.
- **Web UI:** Experiment lists show a score column only for buckets some
  experiment was scored on, plus `eff` and `custom` when present.
- **Web UI:** An experiment shows its judge model and reasoning effort, and
  experiment lists have an optional `judge` column.
- **Web UI:** The Agents page lists archived agents under Archived (N), so
  you can open one and restore it.
- **Web UI:** An empty workspace you can't write to says it's read-only
  instead of suggesting `evalkit run` or `evalkit sync`.

### Fixes

- **Web UI:** Fixed Reviews and Runs keeping an old error after a later
  load succeeds.
- **CLI:** Fixed `evalkit traces check` on an unknown agent not saying how
  to create it.
- **Sign-in:** Fixed OAuth clients such as Claude failing to connect to
  `/mcp` with `mcp.oauth` set, because the protected-resource metadata added
  a trailing slash to the issuer.

## 0.1.0

_Released 2026-10-26._ The first public release of evalkit, a self-hosted
system for improving AI agents: mine failures from real runs into eval
cases, have domain experts review them, run them against your agent, and fix
what fails. See the [README](README.md) to self-host it or to connect to an
existing server.
