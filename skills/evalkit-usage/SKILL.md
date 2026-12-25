---
name: evalkit-usage
description: Everyday use of an already-deployed evalkit server from the CLI — install the CLI, log in, sync a suite, run experiments, read scorecards, collect failures, and move cases through review. Use when a developer on a client team needs to do anything with evalkit that is not deploying or upgrading the server itself (that is the evalkit-deployment skill).
---

# evalkit usage

For any developer on a team whose evalkit server is already running. You do
not need to know how the server was deployed; you need its URL and a username
from whoever deployed it.

No server yet, or want a sandbox of your own? The try-it stack runs evalkit on
your machine with your LLM as the judge, and walks a sample agent through an
SDK run with traces: the kit is `try/` in the evalkit-deployment skill, and
the walkthrough is [Try locally](../evalkit-docs/try-locally.md).

`evalkit skills install` puts the evalkit user docs in `evalkit-docs/`
beside this skill; links to `../evalkit-docs/` point there. In the evalkit
repository the same pages are in `docs/user/`, and every evalkit server shows
them under `/docs`. In the docs, `{{origin}}` means your evalkit server's URL.

**The CLI is the reference.** `evalkit --help` lists every command and
`evalkit <command> --help` documents arguments, options and an example. Read
those instead of this file for syntax; this file only says which command does
what and explains the two things the help text cannot: how to get connected
and how case review works.

## Install and log in

1. Install the CLI from PyPI at the server's version. evalkit is on PyPI as
   `evalkit-py` and needs Python 3.12 or newer, in the tool and in any
   project that adds the SDK. `curl <server url>/api/cli` prints the server's
   version:

   ```bash
   uv tool install --reinstall "evalkit-py==<version>"
   ```

   With pipx: `pipx install --force "evalkit-py==<version>"`.
   `<server url>/docs/install` in the web UI shows every command with the
   version filled in. `evalkit --version` prints what you have.

   For SDK runs, add evalkit to the project at the same version:
   `uv add "evalkit-py==<version>"`; `uv.lock` pins it. To keep evalkit
   out of the app's dependencies, run the eval script with
   `uv run --with "evalkit-py==<version>" python run_evals.py` instead.
   After a server deploy, local and SDK runs refuse to start until the
   versions match: run `evalkit update` from the project root, which
   reinstalls the CLI, moves the `evalkit-py` pin in `pyproject.toml` (and
   runs `uv sync`) and refreshes the skills `evalkit skills install` put in
   your repos, in one step.
2. `evalkit login` logs in to hosted evalkit, `https://evalkit.inferedge.com`,
   and prints that server first. For any other server pass `--url`, e.g.
   `evalkit login --url https://evalkit.internal`.
   The login is stored in
   `~/.evalkit/config.toml`. The CLI talks to one server at a time; logging
   in again replaces the stored login. Dev and prod are shared workspaces on
   that server (`@dev`, `@prod`), not separate logins. With single sign-on
   configured on the server, the command opens your browser at your identity
   provider and stores its tokens, which refresh themselves; on a machine
   without a browser, `evalkit login --url <url> --no-browser` prints a URL
   and a code to enter on any device, if the identity provider lets the CLI
   use the device authorization grant; if the command says it doesn't, use a
   machine client of your own (item 3). Without single sign-on (or with
   `--username`) it asks for a password and stores an evalkit token that
   expires after the TTL the deployer configured (default 30 days). When a
   command says `your login has expired`, log in again. `evalkit whoami`
   shows the login kind and when the token expires.
3. Scripts and CI authenticate as a machine user. With single sign-on, set
   `EVALKIT_SERVER_URL`, `EVALKIT_OIDC_CLIENT_ID` and
   `EVALKIT_OIDC_CLIENT_SECRET` (a machine client at the identity provider,
   bound once by an admin with `evalkit users add <name> --subject <sub>`);
   no login step is needed. Without single sign-on, use a dedicated non-admin
   password user and run a non-interactive `evalkit login` at the start of
   every job (see `evalkit login --help`). Never the admin account. See
   [CI sync](../evalkit-docs/ci-sync.md) and
   [Single sign-on](../evalkit-docs/sso.md).
   `EVALKIT_TIMEOUT` (seconds, default 120) sets how long the CLI and SDK
   wait for each server call; it does not change the server's limits on
   its own calls to a harness. Every server
   call needs a login, lint included; only `evalkit lint --offline` runs
   without one, and it skips the checks that need server state. The server
   lint covers everything `--offline` does, fixture keys included, so CI
   needs only the server lint. The lint job and the sync job both use the
   machine user. The sync job targets a shared workspace
   (`--workspace dev`); a machine user is recorded as the changelog actor
   (`--actor` is admin only). Install
   the CLI at the start of the job so CI always runs the server's build:

   ```bash
   uv tool install --reinstall "evalkit-py==$(curl -fsSL "$EVALKIT_SERVER_URL/api/cli" | jq -r .version)"
   ```

The web UI serves at the server URL with the same credentials.

## Workspaces, references and local runs

Every dataset and agent lives in a workspace:

- Every user owns a **personal workspace** named after their username.
- An admin creates **shared workspaces**, e.g. `dev` and `prod`, and adds
  members as `writer` (may sync and create code-driven agents there) or
  `reviewer` (may approve cases there). Only an admin may point a shared
  agent or remote evaluator at a URL, since the server sends that
  workspace's API keys there. `evalkit workspaces list` and
  `evalkit workspaces members list <ws>` show them.
- CI syncs into the shared workspace the deployer picked (usually `dev`).
  Setting that CI up is on the [CI sync](../evalkit-docs/ci-sync.md) page.

References:

- The CLI and SDK accept a bare name (`finance`, `myagent`). It means your
  personal workspace.
- `name@workspace` names any other one: `finance@dev`, `ouragent@prod`.
- API paths and UI URLs always carry `@workspace`.

The agent you pick decides who drives the run:

- An agent without a `harness_url` is code-driven: your own code runs it with
  `run_experiment` (an SDK run), and its trajectories come from its
  OpenTelemetry traces. This is the default way to start, and the try-it
  stack walks through it.
- An agent with a `harness_url` serves the Harness API. Use it for a deployed
  agent: in a shared workspace the server drives it (a server run); in your
  personal workspace your CLI drives it from this machine (a local run).

[Workspaces](../evalkit-docs/workspaces.md) has the
full table, with examples for `dev` and `prod`, and what happens when you run
from several branches.

### Agents and remote evaluators

Agents and remote (HTTP) custom evaluators are rows on the server. You
create them once with the commands below.

```bash
evalkit agents create myagent --trajectory-source otel --mapping mapping.json   # code-driven, your workspace
evalkit agents create ouragent --workspace dev --harness-url https://ouragent.internal/evalkit/v1   # a deployed agent
evalkit evaluators create citation_check --endpoint http://localhost:9000/evaluate
evalkit agents list --workspace dev
```

- `agents create|edit|show|list|archive|restore` and
  `evaluators create|edit|list|archive`. Creating one in a shared workspace
  needs the writer role there.
- An OTel agent (`--trajectory-source otel`) needs `--mapping <preset or file.json>`
  when you create it (see the **connect-traces** skill).
- `agents edit <agent> --trajectory-source otel|atif` switches an existing
  agent. Switching to `otel` takes `--mapping <preset or file.json>`, or reuses the
  agent's last active mapping. It's refused while one of the agent's
  experiments is running; finished experiments keep the source they ran with.
- A run scores with the remote evaluators in the agent's workspace.
- Agents cannot be renamed. Archive one and create another instead.

### evalkit.yaml and credentials

Put an `evalkit.yaml` in your repo. `evalkit run finance --agent myagent`
then syncs `<cases>/finance` to `finance@<you>`, drives `myagent` from this
machine, scores, and writes everything to the server. Run `finance@dev` to
use the shared cases instead (Approved ones only, no sync). `evalkit run`
drives agents with a `harness_url`; for a code-driven agent, run the eval
script with `case_ids=[...]` (see `sdk-runs.md`). Fixture bytes are
read from the `fixtures` directory and uploaded by sha256 on every run or
sync.

```yaml
cases: evalkit/cases            # optional: directory whose children are datasets
fixtures: evalkit/fixtures      # optional: fixture bytes, flat, keyed by filename
credentials:                 # env:NAME references only, never the key itself
  agents:
    myagent: env:MYAGENT_API_KEY             # bare name = your workspace
  evaluators:
    citation_check: env:CITATION_API_KEY
```

- `credentials.agents` here is only for your personal Harness API agents.
  The server drives shared agents (`ouragent@dev`) with keys stored in its
  database (`evalkit agents create|edit … --api-key-env NAME`, by an admin or
  a writer), so an entry for one here is never read. The same holds for
  shared remote evaluators.
- Keys come from the environment.
- An agent or evaluator with no `credentials` entry gets no auth header, and
  the run prints one line saying so.
- `credentials` holds agent and evaluator keys only; a file with
  `credentials.llm_providers` (or `credentials.judges`) fails to load. Your own
  judge's key goes with the run (below).
- `cases` and `fixtures` are only needed to sync your own datasets by name.

### The judge

The judge is chosen per experiment. By default it is the server's
default judge, which an admin sets with `evalkit judge-default set`
(`evalkit judge-default show` prints it). A judge names either an LLM
provider configured on the server or a base URL, never both:

- **Served by an LLM provider on the server (the default):** the evaluators that use a judge
  (`answer_rubrics`, `presentation_judge`, `trajectory_rubrics`) run on the
  evalkit server with its stored key, also in local and SDK runs. No judge
  key is needed on your machine. `evalkit run --judge-provider NAME`
  (`evalkit llm-providers list`) picks another one.
- **Your own judge:** `evalkit run --judge-base-url URL --judge-model M
  --judge-api-key-env NAME` (the env var holding the key), or
  `Judge(base_url=..., model=..., api_key=...)` in the SDK. Those evaluators
  run on your machine. The key is never stored: `evalkit evaluate <id>` and
  `evalkit run … --resume <id>` need `--judge-api-key-env NAME` again; in the SDK, pass the same
  `Judge(..., api_key=...)` to `evaluate_experiment(..., judge=...)`. A
  different judge is refused. Server runs refuse `--judge-base-url`.

`--judge-model` and `--judge-effort` change the rest for one experiment.
The judge model is the name as the provider knows it (`gpt-5` on OpenAI,
`vertex_ai/gemini-2.5-flash` on a LiteLLM proxy). With `--judge-base-url`,
`--judge-api-type` says how to call it (default `openai`).
`evalkit evaluate` reuses the experiment's judge. `tool_trajectory_match`,
`required_tools_called` and `max_response_time` always run on your machine.
Each score records where it ran (`scored_on`: `local` or `server`).

Inside a dataset directory, subfolders become tags (`finance/statement-analysis/x.yaml`
gets the tag `statement-analysis`). `evalkit sync finance` removes cases no longer
on disk and names them. `evalkit sync finance/statement-analysis` never removes:
it names the cases that are no longer under that folder, deleted or moved, and
gives the whole-dataset sync command that removes or moves them. `evalkit run finance --tag statement-analysis`
runs the cases carrying that tag; repeat `--tag` to run the cases carrying any
of several tags. Local runs require the CLI and server versions to match.

## SDK runs

An agent that is a library, a notebook, or a service with its own job runner
does not need a Harness API. Install the SDK into the project (the web UI's
Docs → Install page has the exact command for your server), create a code-driven agent (no `--harness-url`),
and run the experiment from your own code. A local run uses
your own login for the API calls (the one from `evalkit login`, or
`EVALKIT_SERVER_URL` and the machine client variables). The exported traces
need a tracing token, required by `tracing.register`: mint one with
`evalkit tokens create --name <name>` (your personal workspace by default;
`--workspace <ws>` for another) and set the two variables it prints,
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=<server>/api/otel/v1/traces` and
`OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20<token>'`. It never
expires, while a login token runs out under a long-running process and the
export would fail silently.

```python
# run_evals.py — python run_evals.py
from evalkit.sdk import run_experiment, evaluator, tracing
from myagent import MyAgent, setup_tracing

setup_tracing()  # your own OpenTelemetry provider
tracing.register(agent="myagent")  # add evalkit as an export destination
agent = MyAgent()


def task(input: dict, files: list) -> str:
    return agent.ask(input["question"], attachments=[f.path for f in files])


@evaluator(name="citation_check")
def citation_check(case, run) -> float:
    return 1.0 if run.output and run.output.get("citations") else 0.0


if __name__ == "__main__":
    print(
        run_experiment(
            dataset="finance", agent="myagent", task=task, evaluators=[citation_check]
        ).url
    )
```

```bash
# no --harness-url: a code-driven agent. Trajectories come from its spans.
evalkit agents create myagent --trajectory-source otel --mapping openinference
```

Every argument, return value and type of `evalkit.sdk` is in the
[SDK reference](../evalkit-docs/sdk-reference.md).

Rules of the road:

- `run_experiment` is a push model: your process runs the task once per case
  and repetition, exports the agent's OpenTelemetry spans to the server,
  waits for each session to settle, and records runs and scores through the
  API. `dataset`, `case_ids`, `tags`, `repetitions`, `model` and `resume` mean
  what they mean on `evalkit run` (see `evalkit --help`).
- The task's parameters bind **by name** from `input`, `messages`, `files`,
  `model` and `metadata`, in any order; any other required parameter is an
  error, and a task with one parameter of another name (`def task(q)`) gets the
  input.
  - `input`: the case input, minus `files`.
  - `messages`: the conversation so far, for
    [conversation cases](#conversation-cases).
  - `files`: a list of `Fixture` with `name` (the fixture key), `path` (the
    downloaded file) and `context` (the file's description from the fixture
    registry, the text a Harness API agent gets with the file; show it to
    the agent).
  - `model`: the `model` argument of `run_experiment`, else `None`. It is
    the only way the override reaches the agent; `run_experiment` warns
    when `model` is passed and the task has no `model` parameter.
  - `metadata`: `session_id` (the SDK's session id), `experiment_id`
    (`None` on a dry run), `case_id`, `repetition` (from 1) and `tags`.
- In a notebook use `await arun_experiment(...)`; the sync form refuses to
  run inside an event loop.
- A task may return an ATIF document instead of tracing
  (`RunResult(answer=..., trajectory=...)`).
- An agent in another process joins the run in one of two ways: the task
  injects the W3C trace context (`opentelemetry.propagate.inject(headers)`)
  and the agent continues the trace, or the agent stamps its own session id
  (the attribute its mapping's `session_id` rule names) on its root span and the task returns `RunResult(answer=...,
  session_id=...)`. A queue-backed agent that opens its session in a worker
  returns `RunResult(session_id=...)` with the id its own API returns, or
  the task passes `metadata["session_id"]` along with the job and the agent
  uses it as its session id. The **connect-traces** skill has the details,
  including how a shared worker exports only its eval runs if the developer
  wants that: `tracing.eval_run(metadata)` marks a job, and
  `tracing.processor(agent=..., only=tracing.is_eval_span)` keeps every span
  of a marked trace, bridged spans included. Spans from another process go
  through that process's own exporter, which makes its own choice.
- A pipeline that should not touch the global tracer provider, or code that
  hands spans straight to a processor, uses `tracing.processor(agent=...)`
  or `tracing.exporter(agent=...)` instead of `tracing.register`.
- evalkit records fixed capabilities for a code-driven agent (`thinking`,
  `artifacts` and `workspace` false) and never reads them from spans. Pass
  `--provides thinking=true` to `evalkit agents create` (or `edit`) when its
  spans carry the model's reasoning.
- A code-driven agent's case inputs must pass its input schema, by default
  an object with a required string `question`. For other inputs (the agent's own
  `turns` field, structured fields), write a JSON Schema file and run
  `evalkit agents edit <agent> --input-schema schema.json`.
  `run_experiment(dry_run=...)` checks it too.
- Python evaluators (`@evaluator`) see the same payload as the HTTP Custom
  Evaluator API and are selected by name under a case's `evaluators.custom`.
  Re-score with `evaluate_experiment(...)` from the same script;
  `evalkit evaluate` refuses those experiments.
- `dry_run=True` runs one case without creating an experiment and prints
  what the server made of the session. Use it while wiring up tracing, then
  follow the **connect-traces** skill if the span kinds or messages look
  wrong. The mapping you created the agent with decides how spans are read.
- `evalkit traces check <agent> <session id>` is the diagnostic; `evalkit
  tokens create --workspace <ws> --name <name>` mints a collector-only
  tracing token for a deployed agent that cannot carry your login. The web
  UI has the same under Settings › Workspace › Tracing tokens.
- A tracing token covers every agent of one workspace. Each span names its
  agent with the `evalkit.agent` span or resource attribute, or the
  `X-Evalkit-Agent` header; a bare name is an agent in the token's
  workspace. One process that runs several agents calls `tracing.register()`
  with no agent and wraps each agent's work in
  `with tracing.agent("<agent>"):`.
- The agent must exist first (`evalkit agents create`): the first span
  export does not create it. Writers of the workspace mint and revoke its
  tokens (`evalkit tokens list` / `revoke <id>`, with `--workspace`); any
  writer may revoke any of them. Older agent tokens keep working until
  removed: `evalkit tokens list --legacy` finds them.

## Conversation cases

A case with a `conversation` block is played over several user turns and
stored as one run. The **authoring-eval-cases** skill covers writing them.

- **Which agents play them:** an SDK run's task needs a parameter named
  `messages`: the conversation so far as `{"role", "content"}` dicts, the new
  user message last. evalkit calls the task once per turn; without the
  parameter `run_experiment` raises `TypeError`. A harness must declare
  `accepts.conversation` and `provides.trajectory` and serve its own
  trajectories; other agents skip these cases, and `evalkit run` says how many.
  See [SDK runs](../evalkit-docs/sdk-runs.md#conversations).
- **The simulated user:** in `simulated` and `hybrid` cases the experiment's
  judge model plays the user. `evalkit run --simulator-model M`,
  `--simulator-temperature` and `--simulator-seed` change that for one
  experiment; in the SDK, pass `simulator=Simulator(...)`. A resumed
  experiment keeps its own settings and refuses new ones.
- **Invalid runs:** when evalkit's own judge fails while it plays the user or
  checks a turn, the run is invalid. It is not scored and does not count
  against the agent. Its `invalid_reason` says what failed; fix that, then
  `evalkit run … --resume <id>` runs it again.
- **Flagged runs:** the summary counts conversations in which the simulated
  user left its scenario or the agent gave a figure with no source. Read them
  before trusting their scores.
- **Reliability:** a simulated user does not say the same thing twice, so one
  run proves little. Use `--runs 3` or more and read pass^k: the
  estimated chance that k runs in a row all pass. Invalid runs, `not_tested`
  runs and runs in which the simulated user left its scenario are left out.

## Already have a Harness API?

Keep it. Create the agent with `--trajectory-source otel --mapping <file>`
next to its `--harness-url`, and only the trajectory moves to OpenTelemetry: evalkit still drives the agent through the Harness
API (`evalkit run`, server runs, the Workspace tab), and builds the
trajectory from the spans instead of `GET /runs/{id}/trajectory`. The harness
then has to:

- tag the spans of each run with the run id it returned from `POST /runs`, in
  the attribute its mapping's `session_id` rule names (`session.id` in the
  OpenInference reference, `gen_ai.conversation.id` in gen_ai). The root span
  is enough; children inherit.
  A queue-backed harness whose worker opens its own session can return that
  session id as the `run_id` instead;
- export them to the collector (see the **connect-traces** skill). The
  harness learns that a run is an eval run from the `metadata` of
  `POST /runs` (`experiment_id`, `case_id`, `repetition`); a harness that
  exports only eval runs passes that to `tracing.eval_run`, with the
  `run_id` as `session_id`;
- declare `provides.trajectory: false`, or drop the trajectory endpoint.

Move to the SDK (`run_experiment`, no `harness_url`) only to stop hosting
the harness. You lose server-started runs and the Workspace tab, and
`run_experiment` refuses an agent that has a `harness_url`, so it is one or
the other per agent. Do not create a second agent for the same code just to
use `run_experiment`: the two names get separate run histories, tokens and
mappings.

## What evalkit can see of your agent

Each Harness API endpoint lets evalkit do one thing. This table is about
agents that have a Harness API (deployment paths 3b and 3c). On the SDK +
traces path (3a) there is no harness and none of these endpoints exist; those
runs show only what the task returns and the spans it exports.

| Endpoint | Lets evalkit | Capability flag |
| -- | -- | -- |
| `GET /capabilities` | gate evaluators on what the agent supports | part of every Harness API |
| `POST /runs` | invoke the agent on a case | part of every Harness API |
| `GET /runs/{id}` | wait for the run, read its answer and output | part of every Harness API |
| `GET /runs/{id}/trajectory` | read the trajectory (or take it from traces for an `otel` agent) | `provides.trajectory` |
| `GET /runs/{id}/files[/{path}]` | read the workspace: the run's Workspace tab and artifact copies | `provides.workspace` |
| `GET /runs` | list the agent's sessions on the Runs page | `provides.run_listing` |
| `POST /runs/{id}/stop` | cancel a run that hit its time limit | `accepts.stop` |
| `POST /runs/{id}/cleanup` | remove what the run's session created, once the run is stored | `accepts.cleanup` |

The Workspace tab needs the files endpoints, so a code-driven agent never has one.
If a developer wants to see the files an agent wrote, the agent needs a
Harness API with at least the files endpoints; its trajectory can still come
from traces (a harness agent with `--trajectory-source otel`). The web UI's Docs →
Harness API page has the full table.

## Which command

| You want to | Command |
|---|---|
| See what datasets exist and their versions | `evalkit datasets list` (`--workspace dev` for one workspace) |
| See one dataset's last sync, case count and review progress | `evalkit datasets show <dataset>` |
| List a dataset's cases with review state, tags and fixtures (to pick `--case-id`s) | `evalkit datasets list <dataset>` (`--state`, `--tag`) |
| Check case YAML before pushing | `evalkit lint` |
| Check case inputs against an agent's `input_schema` (on demand, not CI) | `evalkit lint <dir> --agent <name>` |
| Publish a dataset directory to your workspace (or `--workspace dev` as a writer there) | `evalkit sync` |
| Run a dataset against an agent (yours from this machine, or a shared one on the server) | `evalkit run` |
| Create or change agents and remote evaluators | `evalkit agents`, `evalkit evaluators` |
| See workspaces and who can write or review in them | `evalkit workspaces` |
| Check which server and user the CLI uses | `evalkit whoami` |
| Show one experiment: dataset, agent, status, progress and its link in the web UI | `evalkit status <id>` (`evalkit experiments list` gives the ids) |
| Read an experiment's scorecard, or compare it with another | `evalkit summary <id>` (`--baseline <id>`); it ends with the experiment's link |
| List an agent's runs: app runs (outside any experiment) and eval runs, with status and duration | `evalkit runs list` (`--source app\|eval`; `--since`, `--until` on a session's newest run that evalkit has stored or the harness lists in the window, so on a personal agent, whose app runs are not stored, a session can show in every window it had a run in; `--session-since`, `--session-until` on when the session started) |
| Pull runs to a local directory (ATIF trajectories, case versions, scores) for diagnosis or profiling | `evalkit runs pull <agent>` (same filters, `--limit`, `--offset`) or `evalkit runs pull --experiment <id>` |
| See or fetch a pulled run's workspace files and full tool outputs | `evalkit runs files <pull dir> <run_id>` lists the tree; add `--path <file or folder>` to fetch only those |
| Generate new eval cases from an agent's app runs (production, staging or manual traffic) | the `eval-driven-development` skill, Loop 2 (`runs list` / `runs pull --source app`, then analysis and authoring) |
| Re-score recorded runs after an evaluator change, or retry evaluators that errored | `evalkit evaluate` (`--refetch-trajectories` for runs whose trajectory arrived late) |
| Inspect a traced session, push or list a span mapping | `evalkit traces` (subcommands `check`, `mapping push`, `mapping activate`, `mapping list`, `import`) |
| Mint, list or revoke a collector token for a deployed agent | `evalkit tokens` |
| Move cases through review | `evalkit review` (subcommands below) |
| Ask about runs, failures, usage or experiments from Claude, Cursor or Codex | the MCP server at `{{origin}}/mcp` (below) |
| Update the CLI and a project's `evalkit-py` pin to the server's version | `evalkit update` |
| Add the SDK to a project | `uv add "evalkit-py==<server version>"` |
| Vendor these skills into a repo | `evalkit skills install` |

Commands that show, create or change one item with a page in the web UI end
with `link: <url>`, that page. Give the developer the link.

| Item | Page | Commands that print its link |
|---|---|---|
| Experiment | `/experiments/<id>` | `run`, `evaluate`, `status`, `summary`, `runs pull --experiment` |
| Dataset | `/datasets/<dataset>` | `sync` (and `run`, which syncs first), `datasets create`, `datasets show` |
| Case | `/datasets/<dataset>/cases/<case id>` | `review show <dataset> <case id>`, `review approve` (one link per case), `review request-changes`, `review comment`, `review resolve` |
| Agent | `/agents/<agent>` | `agents create`, `agents edit`, `agents show`, `agents archive`, `agents restore` |
| Agent run | `/runs/<agent>/<run id>` | `traces check`, `traces import <agent> <session id>`; `runs pull --run-id` and `runs list --json` (each row's `url`), except for a personal agent with a harness, whose runs the server cannot reach |

`experiments list`, `datasets list`, `agents list` and the commands that list
cases (`datasets list <dataset>`, `review show <dataset>`, `review queue`) end
with a line naming the command that shows one item and its link. Remote
evaluators, workspaces, trace sources and LLM providers have no page of their
own, so their commands print no link.

Read `evalkit <command> --help` before you run a command. It is the source of
truth for how the command behaves: for example, `run` executes only Approved
cases on shared datasets (personal datasets run every case) and checks
inputs against the agent's schema, `sync` on a directory prunes, and
`collect` bundles only failures unless `--all`.

Cases that need input files name a fixture key; see
[`references/suite-fixtures.md`](references/suite-fixtures.md) for how to
register the file and upload its bytes before you sync.

## Case review

Review applies to datasets in shared workspaces. Datasets in a personal
workspace have no review state. Review never filters a run: `evalkit run`
executes every case the selection picks, whatever its state. Review decides
what gets promoted (below).

Every case in a shared suite dataset is in exactly one review state, derived from
its current content hash and the latest decisive event recorded at that
hash. Editing a case changes the hash, so an edit resets it to Unreviewed on the
next sync unless carry-over applies (below).

```mermaid
stateDiagram-v2
    [*] --> Unreviewed: sync creates case

    Unreviewed --> ReviewRequested: request review
    Unreviewed --> Approved: approve
    Unreviewed --> ChangesRequested: request changes

    ReviewRequested --> Approved: approve
    ReviewRequested --> ChangesRequested: request changes
    ReviewRequested --> ReviewRequested: request review (new reviewer)

    ChangesRequested --> ReviewRequested: request review
    ChangesRequested --> Approved: approve

    Approved --> ChangesRequested: request changes (retrospective)
    Approved --> ReviewRequested: request review (retrospective)

    Approved --> Unreviewed: edit and sync
    Unreviewed --> Unreviewed: edit and sync
    ReviewRequested --> ReviewRequested: edit and sync (carry-over)
    ChangesRequested --> ReviewRequested: edit and sync (carry-over)

    Approved --> [*]: promoted to the target workspace (if linked)
```

| State | Meaning |
|---|---|
| Unreviewed | No decisive event at the current content. Every new or edited case starts here. |
| Review requested | Someone asked a reviewer to look at this content. |
| Changes requested | A reviewer looked and wants an edit. |
| Approved | A reviewer approved this exact content. In a promotion source, approving promotes it. |

Rules the diagram encodes:

- Any decisive event may be recorded from any state; the latest one wins.
  Requesting review or changes on an Approved case is a retrospective
  re-review.
- An edit is not an event. Re-syncing a case that was in Review requested or
  Changes requested carries the request over to the new content, so a fix
  goes straight back to the reviewer instead of silently becoming Unreviewed.
- Only **reviewers** of that workspace (`evalkit workspaces members list
  <ws> --role reviewer`) may approve or request changes. Everyone can author,
  sync to their own workspace, request review and comment; a comment is
  resolved by its author or a reviewer. Syncing to a shared workspace needs
  the writer role there, which is why CI usually does it as admin.

### Promotion between workspaces

An admin can link two shared workspaces, a **promotion source** and a
**promotion target**: `evalkit workspaces promote-to dev prod`. From then on,
approving a case in `finance@dev` also writes that exact version into
`finance@prod`, already Approved, together with the `dev` overlays that extend
it. Nothing else reaches the target:

- `evalkit sync --workspace prod` and review decisions on `prod` datasets are
  refused with a 409 that names the source. Comments are still allowed; the
  case page on the target links to the same case in the source.
- A whole-dataset sync that removes a case from the source also removes it
  from the target. A reviewer who requests changes on the version the target
  holds also removes it from the target. Both print `removed from
  finance@prod: <case id>`, and the target's sync row records `removed` and
  `removal_reason` (`removed_from_source` or `changes_requested`). Approving a
  fixed version promotes it again. A case that comes back to the source at a
  version whose latest decision is an approval goes back to the target on
  that sync.
- Requesting changes in the source on a version newer than the one the
  target holds leaves the target untouched. The target keeps its approved
  version until a newer one is approved in the source.
- Approving the same content again changes nothing in the target except the
  overlays, which are refreshed.
- The target dataset must exist first: `evalkit datasets create finance@prod`
  (a writer of `prod`). Datasets synced into the target *before* the link
  keep their cases; those stay Unreviewed there, and still run, until a
  version is approved in the source.

Both case pages show the twin: on the source, "prod: same version · approved
…" / "ahead of prod" / "not in prod"; on the target, "newer in dev" / "removed
in dev". The `twin` field on `GET /api/datasets/<ref>/cases` carries the same
information. `evalkit workspaces list` shows the link (`promotes to prod` on
the source row, `promoted from dev` on the target row); `promote-to <source>
--none` clears it. One target per source, one source per target, no chains.

Commands, in the order a case usually moves: `evalkit review request` →
reviewer runs `evalkit review queue` → `evalkit review approve` or
`evalkit review request-changes` → author edits, syncs (carry-over) →
reviewer approves. `evalkit review show` prints state, changelog and comments
for a case; `evalkit review comment` and `evalkit review resolve` handle
discussion. The same actions are available on the case page in the web UI.

## From an MCP client

The server is also an MCP server at `{{origin}}/mcp`, for answering
questions from a coding agent or chat client without the CLI: an agent's runs
in a window, why a run failed, usage by day, user or tool, a run's
trajectory and files, and experiments with per-case scores. It cannot change
anything.

Connect with your evalkit login token (the one `evalkit login` stored in
`~/.evalkit/config.toml`):

```bash
claude mcp add --transport http evalkit {{origin}}/mcp --header "Authorization: Bearer $EVALKIT_TOKEN"
```

If your deployer configured `mcp.oauth`, an OAuth client (Claude, Cursor,
Codex) connects with the URL alone and signs in through your identity
provider. Tracing tokens and older agent tokens are refused. The tools, their limits and the shape of
what they return are in [MCP](../evalkit-docs/mcp.md).

## Deeper work

- Connecting an agent's OpenTelemetry traces, and writing a span mapping
  when its instrumentation is custom: the **connect-traces** skill.
- Writing or editing cases: the **authoring-eval-cases** skill.
- Turning a failing experiment into agent fixes: the
  **eval-driven-development** skill.
- Anything about the server itself — config, credentials, shared
  workspaces, upgrades, user accounts — is the deployer's job and the
  **evalkit-deployment** skill.

For bugs, feature requests and feedback on evalkit, open an issue at https://github.com/inferedge-ai/evalkit/issues; questions go to https://github.com/inferedge-ai/evalkit/discussions.
