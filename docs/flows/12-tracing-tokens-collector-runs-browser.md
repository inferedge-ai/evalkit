# 12. Tracing tokens, the collector, and the Runs browser

A deployed agent that cannot carry a person's login exports OTel spans to evalkit with a tracing token. One tracing token covers every agent of one workspace, so a deployment that runs several agents needs one token. People then browse each agent's sessions and trajectories in the Runs browser, alongside runs from experiments.

## Actors

- **Developer / admin**: creates the agents (`evalkit agents create … --trajectory-source otel --mapping file.json`, see flow 13), then mints, lists and revokes the workspace's tracing tokens, from the CLI or Settings › Workspace › Tracing tokens in the UI.
- **CLI**.
- **Deployed agent**: the client's agents in their own environment, with an OTLP/HTTP exporter pointed at the collector.
- **evalkit server**: the collector (`/api/otel/v1/traces`) stores spans per agent and session; serves sessions as ATIF trajectories; lists runs per agent.
- **Harness**: for shared harness agents, the Runs browser adds the harness's own run list, fetched live.
- **Viewer**: browses `/runs` in the UI.

## Sequence

### Mint a token and export

```mermaid
sequenceDiagram
  actor D as Developer / admin
  participant CLI
  participant S as evalkit server
  participant A as Deployed agent

  D->>CLI: evalkit tokens create --workspace dev --name deploy [--description …]
  CLI->>S: POST /api/workspaces/dev/tracing-tokens
  S->>S: workspace must not be archived<br/>shared workspace → admin or writer; personal workspace → its owner
  S-->>CLI: token id + secret (shown once)
  CLI-->>D: "tracing token #lt;id#gt; 'deploy' for @dev." + secret (ekt_…)<br/>+ OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=#lt;server#gt;/api/otel/v1/traces<br/>+ OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20#lt;secret#gt;'
  D->>A: set the two variables; name the agent on each span
  loop as the agents work
    A->>S: OTLP/HTTP POST spans (protobuf or JSON, optional gzip)
    S->>S: check size and token; group spans by evalkit.agent<br/>(span attribute, then resource attribute, then X-Evalkit-Agent header)
    S->>S: each named agent must be in the token's workspace, exist and be live
    S->>S: spans that name no agent: non-AI spans refused; AI spans per trace: the agent already holding the trace,<br/>else, when a span maps to kind llm, auto agent #lt;service.name#gt;:#lt;earliest LLM span name#gt; in the token's workspace, created with a detected preset,<br/>else refused
    S->>S: session id from each agent's active mapping<br/>(the app-run pass later gives a settled trace with no session id and an LLM span its trace id)
    S-->>A: 200 (with partial_success: rejected_spans, error_message when spans were refused)
  end
  D->>CLI: evalkit tokens list --workspace dev / revoke #lt;id#gt; --workspace dev
  CLI->>S: GET / DELETE /api/workspaces/dev/tracing-tokens
  CLI-->>D: "#lt;id#gt; #lt;name#gt; ekt_a1B2c3d4… by #lt;user#gt; last used #lt;time|never#gt;" / "revoked #lt;id#gt;"
```

### Browse runs

```mermaid
sequenceDiagram
  actor V as Viewer
  participant UI
  participant S as evalkit server
  participant H as Harness

  V->>UI: /runs, pick an agent
  UI->>S: GET agents
  UI->>S: GET agent runs (query, user id, "no session", page)
  alt agent's trajectories come from OTel
    S-->>UI: sessions from collected spans, linked to experiment runs where known (case id, experiment)
  else shared harness agent
    S->>H: list runs (query, user, limit, offset)
    S-->>UI: stored agent runs merged with the harness list, de-duplicated by run id, newest first
  else personal harness agent
    S-->>UI: stored agent runs (from its local experiments)
  end
  V->>UI: open /runs/:agent/:runId
  UI->>S: GET run trajectory
  S-->>UI: ATIF (stored / built from spans / fetched from harness)
  UI-->>V: Trajectory, Cost, Timing, Workspace tabs, link to the experiment case when linked
```

## Expected outcomes

- Agent references are always `name@workspace` in API paths and UI URLs (e.g. `research-agent@dev`); the CLI also takes a bare name for your personal workspace.
- `tokens create` prints the secret once, with the two variables to set on the deployment. The UI's New token dialog shows the same, once. `--workspace` defaults to your personal workspace.
- The secret reads `ekt_<tenant>_<workspace>_<secret>` (`ekt_default_dev_…` on a single-tenant server). `tokens list` and the UI show it up to the first 8 characters of the secret, then `…`, never the whole secret.
- The token never expires and only works on the collector.
- A token exports spans for any agent of its workspace. A bare agent name means an agent in that workspace. One batch may name several agents.
- The collector never creates a named agent: it must exist first. Spans that name no agent are kept only when they are LLM, agent or RAG spans, and get an auto agent, created on the first batch, when their trace holds an LLM span. Other unnamed spans are refused through OTLP partial success: the response is 200 with `rejected_spans` and `error_message`, and the batch's other spans are stored.
- Anyone who can read the workspace lists its tokens. Only writers of the workspace mint and revoke them, and any writer may revoke any token of the workspace, not only their own.
- Token names are unique among the workspace's live tokens; a revoked token's name can be reused.
- Archiving a user, or removing them as a writer, leaves the tracing tokens they minted working: tokens belong to the workspace. Revoke one with `evalkit tokens revoke <id> --workspace <ws>`.
- Older agent tokens, each bound to one agent, keep exporting until they are removed. `evalkit tokens list --legacy` lists them and `evalkit tokens revoke <id> --legacy` revokes one.
- Spans from a token show up as sessions under their agent in `/runs` within seconds; a session's trajectory is readable once it settles.
- An agent without an active mapping still has its spans stored, but without a session id.
- Every run evalkit starts or collects is an agent run that owns its trajectory: server runs, local runs, SDK runs and collected sessions.
- For OTel agents the search box filters by session id prefix, and "no session" lists traces without a session id.
- For harness agents the search box filters by id prefix or title, and the query goes to the harness unchanged.
- If the harness is unreachable, stored runs still show, with the note `harness unreachable — showing the runs evalkit stored.`
- Trajectories come from evalkit's storage when stored, else from the spans or the harness. Files and the workspace zip come from the harness for shared agents.
- Runs that came from an experiment show their case id and link back to the experiment run.
- A revoked token gets 401 on its next export.

## Error cases

- Exporting for an unknown agent: 404 `unknown agent: <ref> — create it with evalkit agents create`.
- Minting without write access to the workspace: 403 `you cannot write to @<ws>`. Revoking without it: 403 `you cannot revoke tracing tokens of @<ws>`.
- Minting in an archived workspace: 409 `workspace <name> is archived`.
- Minting a second live token with the same name: 409 `@<ws> already has a tracing token named '<name>'`.
- Revoking an unknown or already revoked token: 404 `unknown tracing token <id> in @<ws>`.
- `POST /api/tokens` (the old agent token mint): 410, naming `evalkit tokens create --workspace <workspace> --name <name>`.
- Exporting to an archived agent the batch names: 409 `agent <ref> is archived`. Spans that name no agent and would go to an archived auto agent are refused through partial success instead: `<n> spans go to the archived agent <ref>; restore it to collect them`.
- Exporting to an agent in an archived workspace: 409 `workspace <name> is archived`.
- Tracing token used on any other API or on `/mcp`: 401.
- Older agent token used on any other API: 403 `agent tokens may only export traces`.
- Tracing token batch naming an agent in another workspace: 403 `token is bound to @<ws>, batch names <ref>`.
- Login token export for an agent the user cannot write: 403 `you cannot export traces for <agent>`.
- Batch over `otel.max_batch_bytes` (also after gunzip): 413.
- Revoked or unknown token: 401.
- Run the harness no longer has: 404 `not found on the harness: wrong path, or the harness no longer has it`.
- OTel session with no spans: 404 `no spans for this session`.
- A missing agent or run in the UI shows a 404 linking one level up.
- A session whose span attributes exceed `otel.max_session_bytes`: 413 "session S of agent A holds N MiB of span attributes, over this server's otel.max_session_bytes (L MiB); …".
