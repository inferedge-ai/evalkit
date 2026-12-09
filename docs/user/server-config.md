# Server config: `config.yaml`

`config.yaml` configures one evalkit server. `evalkit serve`, `evalkit db upgrade` and `evalkit db downgrade` read it (`--config`, default `./config.yaml`) and load the `.env` beside it; the environment wins. It is not `evalkit.yaml`, the developer config ([Config](config.md)).

Any value can be `env:NAME` (required) or `env:NAME:<default>`. Unknown keys fail the start.

`evalkit init-server` writes one for a single machine, with a smaller database pool than the defaults below.

## Database pool and scoring

| Key | Default | `init-server` | What it does |
| -- | -- | -- | -- |
| `db.pool_size` | `20` | `5` | Connections one server keeps open to Postgres. |
| `db.max_overflow` | `10` | `5` | Extra connections opened under load. |
| `db.pool_timeout_seconds` | `5` | `5` | A request that waits this long for a connection gets `503` with `Retry-After`. |
| `runner.evaluation_concurrency` | `16` | `4` | Runs a server run scores at once; also the most a run may ask for. |

- One server holds at most `pool_size + max_overflow` connections.
- Keep `(pool_size + max_overflow) × servers` well under Postgres `max_connections` (`100` on a stock Postgres), with room for migrations and `psql`. Ten servers at the defaults need 300 and fail with `FATAL: sorry, too many clients already`.
- The job worker inside each server opens its own connections: `worker.concurrency + 3`. That is 5 at the default; count them too.
- Keep `evaluation_concurrency` under `pool_size`: each run being scored holds a connection while it saves.
- The CLI and the SDK retry a `503`. A server run does not; if one fails for lack of a connection, `evalkit evaluate <experiment>` finishes it.

## Every key

| Key | Default | What it does |
| -- | -- | -- |
| `server.base_url` | required | The URL in links the CLI prints. `evalkit serve` binds its port (`8020` when it has none) unless `--port` is given. |
| `server.accent_color` | none | A CSS color for a strip along the top of every web UI page, so each environment is told apart at a glance. |
| `db.url` | required | Postgres URL, e.g. `postgresql+psycopg://localhost/evalkit`. |
| `db.migrate_on_start` | `false` | Run `evalkit db upgrade` at startup. |
| `db.pool_size`, `db.max_overflow`, `db.pool_timeout_seconds` | `20`, `10`, `5` | See [Database pool and scoring](#database-pool-and-scoring). |
| `blob.url` | required | Where trajectories, artifacts and fixtures go: `file:///path` or `s3://bucket/prefix`. |
| `runner.evaluation_concurrency` | `16` | See [Database pool and scoring](#database-pool-and-scoring). |
| `worker.embedded` | `true` | The server runs the job worker that [stores app runs](tracing.md#stored-app-runs). Set it to `false` and run `evalkit worker --config config.yaml` as its own process to keep jobs away from API requests. With `false` and no such process, no job runs. |
| `worker.concurrency` | `2` | Jobs one worker runs at once. The worker opens this many Postgres connections plus 3. See [Database pool and scoring](#database-pool-and-scoring). |
| `worker.delete_jobs` | `never` | Which finished jobs the worker deletes from `procrastinate_jobs` at once: `never`, `successful` or `always`. Kept jobs show what ran and when. |
| `worker.job_retention_hours` | `168` | A daily job deletes finished jobs older than this. |
| `cost_map.source` | `bundled` | The LiteLLM cost map: `bundled`, or a path or URL. |
| `auth.token_ttl_hours` | `720` | How long a login token lasts. |
| `mcp.oauth` | none | Also accept an OAuth provider's JWTs at `/mcp`: `issuer`, `jwks_uri`, `audience` (none), `algorithm` (`RS256`), `scope` (`evalkit:read`). See [MCP](mcp.md). |
| `otel.settle_seconds` | `10` | A session is settled when its newest span arrived longer ago than this. |
| `otel.max_batch_bytes` | `16777216` (16 MB) | One OTLP export request; `413` beyond it. |
| `otel.max_session_bytes` | `402653184` (384 MB) | Span attributes one session read loads; `413` beyond it. Size it with the server's memory. |
| `otel.import_page_traces` | `25` | Traces per request to a trace source during an import. |
| `limits.fixture_upload_bytes` | `524288000` (500 MB) | One fixture file uploaded by `evalkit sync`. |
| `limits.experiment_blob_bytes` | `524288000` (500 MB) | One trajectory or artifact written by a local run. |
| `limits.case_upload_bytes` | `52428800` (50 MB) | The case YAML of one `evalkit sync` or lint. |
| `limits.request_bytes` | `10485760` (10 MB) | Any other request body. |
| `sentry` | none | Report server errors to Sentry: `dsn` (required), `environment`, `traces_sample_rate` (`0.0`), `max_request_body_size` (`never`, `small`, `medium` or `always`). |
| `encryption_key` | none | Fernet key that encrypts stored API keys. The server refuses to start without it once any exist. |
| `allow_private_endpoints` | `false` | Let agents, evaluators, LLM providers and trace sources point at loopback, private or link-local addresses. With it off, the server checks the address when a URL is saved and again on every connection to it, and connects to the address it checked. |
| `trusted_endpoints` | `[]` | URLs whose origin (scheme, host and port) is always allowed, even when it is a private address and `allow_private_endpoints` is off, for example an in-cluster LLM gateway: `["http://litellm:4000"]`. Each must be an `http` or `https` URL with a host and no user; the path is ignored, and a URL must spell the host exactly as listed. Any path on a listed origin is open to every agent, remote evaluator, LLM provider and trace source, and any writer of a shared workspace can create agents and evaluators, so list only services that check their own credentials. |
| `trusted_llm_endpoints` | `[]` | Exact LLM provider base URLs the server offers to every tenant as a managed provider, for example its own LLM gateway: `["http://gateway:4000"]`. A provider at one of these base URLs passes the address check even when it is a private address. Nothing else does: agents, remote evaluators, trace sources and providers at any other path on the same host are checked as usual. The match ignores the host's case, a default port and a trailing `/`. The server makes managed providers itself, by writing them to the database. The API, CLI and web UI show a managed provider with `managed: true` and no base URL, refuse to create a provider at a managed base URL with the same 400 as for any private address, and refuse to change a managed provider's base URL, API type or key (403); archive and restore still work. Each entry must be an `http` or `https` URL with a host and no user. |

LLM providers, the default judge and stored API keys live in the database, not here: set them with `evalkit llm-providers`, `evalkit judge-default set` and `evalkit agents edit`.
