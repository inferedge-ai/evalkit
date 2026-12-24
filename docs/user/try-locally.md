# Try evalkit locally

The try-it stack runs evalkit on your machine and walks you through the
default way to connect an agent: an **SDK run with OpenTelemetry traces**.
Your Python code calls the agent once per case. The agent's spans go to
evalkit, evalkit turns them into a trajectory, and your LLM judges the
answers. The kit includes a small sample agent that calls your LLM, so you
get a real scorecard before you touch your own agent.

It is not a deployment: it uses a demo admin password and keeps everything
on one machine. For a real deployment, follow the evalkit-deployment skill.

## What you need

- `uv`.
- An OpenAI-compatible LLM endpoint (OpenAI, a LiteLLM proxy, vLLM, Ollama,
  ...) that supports tool calls and structured output, with its base URL, API
  key and model name. The sample agent and the judge both use it.
- Either Postgres 15 or newer running on this machine (without Docker), or
  Docker with Compose v2 (with Docker).

## Start the server

Pick one way. Both end with the server on the port you picked (8020 by
default) and the try kit in a folder, and the steps after this section are the
same.

To use another port, run `evalkit init-server --port 9500` without Docker
(`evalkit serve` reads it from `config.yaml`), or set `EVALKIT_PORT=9500` in
`.env` with Docker.

### Without Docker

evalkit is on PyPI as `evalkit-py` and needs Python 3.12 or newer. Install it with the server extra, then
let `evalkit init-server` set up the rest:

```bash
uv tool install --reinstall "evalkit-py[server]=={{version}}"   # or: pip install "evalkit-py[server]=={{version}}"
evalkit init-server
cd evalkit-try
evalkit serve
```

`init-server` asks for the Postgres URL (default
`postgresql+psycopg://localhost/evalkit`), your LLM's base URL, model and API
key, and the admin password (default `evalkit-admin`). A question is skipped
when its flag or environment variable is set (`evalkit init-server --help`
lists both); `--yes` never asks. It then:

- creates the database when it does not exist, and migrates it
- registers your LLM as the LLM provider `test-llm` and makes it the default judge,
  with its API key stored encrypted in the database
- copies the try kit into `./evalkit-try`
- writes `config.yaml` there, with blobs stored under `evalkit-try/data` and a
  database pool sized for one machine ([Server config](server-config.md) lists
  every key and its default)
- writes `.env` beside it, with your LLM settings, the admin password and the
  key that encrypts stored API keys; `evalkit serve` reads it. Keep `.env`:
  without that key the server cannot read the stored LLM key

Leave `evalkit serve` running and use another terminal for the steps below,
from the `evalkit-try` folder. The CLI is already installed, so skip the
install command in step 1.

### With Docker

The kit is `skills/evalkit-deployment/try/` in the evalkit repository, and the
server image holds a copy. The first `--build` takes a few minutes (it builds
the web UI and installs the server); later starts take seconds.

From an evalkit checkout, compose builds the image:

```bash
cd skills/evalkit-deployment/try
cp -n .env.example .env          # fill in LLM_BASE_URL, LLM_API_KEY, LLM_MODEL
docker compose up -d --wait --build
```

With the server image instead, copy the kit out of it first:

```bash
export EVALKIT_IMAGE=<registry>/evalkit:<tag>
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/out" "$EVALKIT_IMAGE" \
  evalkit init-server --kit-only --dir /out/evalkit-try
cd evalkit-try
cp -n .env.example .env          # fill in LLM_BASE_URL, LLM_API_KEY, LLM_MODEL
docker compose up -d --wait
```

Compose starts Postgres and the evalkit server, with your LLM as the judge.
`--wait` returns once the server is healthy. The server runs migrations on
every start.

### What's in the kit

| File | What it is |
| -- | -- |
| `agent.py` | The sample agent. It answers questions about Acme Widgets, a made-up company, by calling your LLM with one tool, `lookup_financials`. It records each model call and tool call as an OpenTelemetry span, using the GenAI semantic conventions. |
| `run.py` | The SDK run: `tracing.register` sends the spans to evalkit, and `run_experiment` calls the agent once per case and scores the answers. |
| `cases/acme/` | Five cases in two folders (tags), with answer rubrics and a tool check. |
| `evalkit.yaml` | Where the cases are. |
| `.env` | Your LLM settings and the server's secrets. `evalkit serve`, docker compose and `run.py` load it. |
| `config.yaml` | The server's config. |
| `docker-compose.yml`, `.env.example` | With Docker only: the stack, and the template for its `.env`. `init-server` leaves them out. |

## 1. Install the CLI and log in

```bash
uv tool install --reinstall "evalkit-py=={{version}}"   # with Docker only
evalkit login --url {{origin}} --username admin --password evalkit-admin
```

`{{version}}` is the server's version; `curl {{origin}}/api/cli`
prints it.

`evalkit login` replaces any login you already saved. To keep it, skip
`evalkit login` and give this shell a token for the try-it server instead
(this needs `jq`):

```bash
export EVALKIT_SERVER_URL={{origin}}
export EVALKIT_TOKEN=$(curl -fsSL -X POST {{origin}}/api/auth/login \
  -H 'content-type: application/json' -d '{"username": "admin", "password": "evalkit-admin"}' | jq -r .token)
```

`run.py` declares its own dependencies at the top of the file, so
`uv run run.py` installs what it needs on the first run. The kit pins evalkit
to the server's version when `evalkit init-server` copies it. In an evalkit
checkout, run the kit's scripts with the checkout instead:
`uv run --project ../../.. python run.py`.

## 2. Connect the agent's traces

Create the agent. Its trajectories come from its spans, read with a span
mapping: which span attribute holds the model, the messages, the tokens and
each tool call. The sample agent's spans follow the GenAI semantic
conventions, so evalkit's `gen_ai` mapping preset reads them as it is:

```bash
evalkit agents create analyst --trajectory-source otel --mapping gen_ai
```

`run.py` sends the agent's spans with a tracing token. Make one for your
personal workspace, where `analyst` lives:

```bash
evalkit tokens create --name try
```

It prints the token once, with two variables. Export them in the terminal
that runs `run.py`:

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT={{origin}}/api/otel/v1/traces
export OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20<token>'
```

Run one case without creating an experiment:

```bash
uv run run.py --dry-run
```

It prints the answer, the session id with a count of its spans by kind and
the mapping version, and whether evalkit built a valid trajectory from them. If no spans arrived,
check that `run.py` calls `tracing.register` before the agent runs.

Then see how the mapping read that session:

```bash
evalkit traces check analyst <session id>
```

It prints one line per check: the session settled, the root span, the
mapping version, the model calls and their token totals, the tool calls
matched to the model's calls, any span attribute the mapping does not read,
and a summary of the trajectory. Every line should have a ✓.

## 3. First scorecard

```bash
uv run run.py
```

`run_experiment` syncs `cases/acme` into your own workspace (`acme@admin`),
runs the five cases, has your LLM judge each answer against its rubrics,
checks that the agent called `lookup_financials`, and prints the scorecard
and the experiment URL. The scores depend on your model. `acme-operating-margin`
asks for a figure the agent has no data for, so it passes only if the agent
says so instead of making one up.

The `answer_rubric_*` rows by rubric type (`factual_retrieval`,
`derived_computation`, `analysis_interpretation`) count only the cases that
have a rubric of that type, so their case counts differ.

Open {{origin}}, log in as `admin` with the admin password, and open the
experiment under the `acme` dataset. Each run shows its trajectory, the
judge's verdict on every rubric and the tool check. The Runs page lists the
raw sessions.

## 4. Iterate

This is the loop you will run on your own agent:

- Change the agent, for example the instructions in `agent.py`, and run
  `run.py` again. Compare the two experiments in the UI.
- Edit or add a case under `cases/acme/` and run again. The run syncs the
  folder first.
- Run one folder: `run_experiment(..., tags=["balance-sheet"])`. A folder's name is a tag on its cases.

## 5. Connect your own agent

Do the same in your own repository:

1. **Traces.** If your agent already emits OpenTelemetry spans (OpenInference
   or GenAI conventions), keep them. If not, add an instrumentor for your LLM
   library, for example `openinference-instrumentation-openai` for the OpenAI
   client (OpenInference publishes one per popular library), or record GenAI
   spans yourself as this kit's `agent.py` does ([Tracing](tracing.md)). The
   connect-traces skill writes or checks the span mapping
   ([Mappings](mappings.md)).
2. **Setup.** Put an `evalkit.yaml` at the root of your repository, with
   `cases:` pointing at your cases directory. Set any keys it names as
   environment variables.
3. **Judge.** Nothing to set up: the evaluators that use a judge run on the
   evalkit server, with the LLM provider configured there as the default
   judge. To judge with your own key instead, see [Config](config.md).
4. **Script.** Copy `run.py`. Pin evalkit in its header to your evalkit
   server's version (`evalkit-py==<version>`), call
   `tracing.register(agent="myagent")` with a tracing token in the
   environment as in step 2, and write a `task` that calls your
   agent with the case input. `uv run run.py` builds an environment from the
   header alone, so add your agent's packages to its `dependencies`. If your
   agent lives in a uv project, you can instead add evalkit to the project
   (see the [Install](install.md) page) and run the script with
   `uv run python run.py`.
4. **Cases.** Add a folder under your cases directory, for example
   `mine/`, and run with `dataset="mine"`. The authoring-eval-cases skill
   covers the format. See [Concepts](concepts.md) for the terms.
5. **Agent and mapping.** Pick the mapping preset for your framework
   ([Framework mappings](framework-mappings.md); `evalkit traces mapping
   presets` lists them), or `openinference` if your spans follow
   OpenInference, and create the agent with it:
   `evalkit agents create myagent --trajectory-source otel --mapping
   openinference`. Do a dry run with your script and `evalkit traces check`
   on its session, as in step 2. For each `!` line, save the preset to a
   file, edit it, upload it as a draft and preview the same session:

   ```bash
   evalkit traces mapping presets openinference > my-mapping.json
   evalkit traces mapping push myagent my-mapping.json
   evalkit traces check myagent <session id> --mapping draft
   ```

   When it reads right, activate it with the version push printed:
   `evalkit traces mapping activate myagent <version>`, or use the agent's
   Mappings tab in the web UI. Runs always use the active mapping. The connect-traces skill walks a
   coding agent through the same loop.

[SDK runs](sdk-runs.md) covers the rest: agents in another process, Python
evaluators, and re-scoring. If the evalkit server
should drive your agent instead of your script (runs started from the UI,
shared agents), implement the [Harness API](harness-api.md).

## Next: run evalkit for your team

The try-it stack is for one machine. For a server your team shares, follow
the [evalkit-deployment skill](https://github.com/inferedge-ai/evalkit/tree/main/skills/evalkit-deployment):
it covers the server image, Postgres, blob storage, the judge, migrations
and the first users and workspaces. A coding agent can walk it with you.
Once the server runs, your teammates start from its own `/docs` page.

## Stop and clean up

Without Docker: stop `evalkit serve` with Ctrl-C. To delete everything, drop
the database you gave `init-server` (`dropdb evalkit` with the default URL)
and remove the `evalkit-try` folder.

With Docker:

```bash
docker compose down        # stop; data stays in the volumes
docker compose down -v     # stop and delete all data
```

## When something fails

- `uv run run.py` cannot find `evalkit-py==<version>`: that version is not
  on PyPI yet (a source build, or a build whose publish job has not finished).
  Run it with the wheel you installed instead:
  `uv run --no-project --with "<path to the wheel>" python run.py`, or
  from an evalkit checkout: `uv run --project <checkout> python run.py`.
  Or wait for the publish.
- `init-server` cannot connect: start Postgres (`brew services start
  postgresql@17`, `sudo systemctl start postgresql`, or Postgres.app), or
  pass `--database-url` with the user and password your Postgres needs, e.g.
  `postgresql+psycopg://me:secret@localhost:5432/evalkit`.
- `init-server` says `config.yaml` exists: you already set up that folder.
  Run `evalkit serve` there, or pass `--force` to write it again.
- `evalkit serve` says a variable is not set: check `.env` beside
  `config.yaml`.
- Compose says a variable is not set: fill in `.env` (copied from
  `.env.example`).
- Compose cannot find `evalkit:try`: outside a checkout, set `EVALKIT_IMAGE`;
  in a checkout, add `--build`.
- The server will not start: `docker compose logs server` (and
  check that `.env` is filled in: the server reads the LLM settings at start).
- The server exits with code 132 and no logs (Apple Silicon): the image is
  older than 0.22.0. Add `OPENSSL_armcap: "0"` to the server's
  `environment:` in `docker-compose.yml`, or use a newer image.
- The judge fails on every case: your endpoint must support structured
  output (`response_format` with a JSON schema). Try another model.
- `evalkit` or `run.py` talks to another server: run the `evalkit login` above
  again, or check `EVALKIT_SERVER_URL`.
