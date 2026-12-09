# 17. Agent, evaluator and trace source admin

Users create and edit agents and remote evaluators in workspaces they can write
to. Admins manage trace sources, LLM providers and the default judge. The
server keeps the API keys it uses as stored keys: encrypted in its database
with `encryption_key`, and never returned. Personal agents and evaluators keep
their keys in `evalkit.yaml`.

## Actors

- **Developer**: manages agents and evaluators in their personal workspace.
- **Writer / Admin**: manages agents and evaluators in a shared workspace
  (`writer` grant or admin), including endpoints and API keys.
- **Admin**: manages trace sources, LLM providers and the default judge.
- **CLI**: `evalkit agents …`, `evalkit evaluators …`,
  `evalkit trace-sources …`, `evalkit llm-providers …`,
  `evalkit judge-default …`.
- **UI**: the Agents page (create and edit form, with an API key field in
  shared workspaces), workspace settings (evaluators, with a key field), the
  admin Trace sources and LLM providers pages (the latter with a Default judge
  form).
- **SDK**: `run_experiment(agent="name", …)`.
- **evalkit server**: stores agent, evaluator, trace source and LLM provider
  records, and the default judge.
- **Harness / remote evaluator**: the client's services. The server calls them
  with their stored key; the CLI or SDK with the key from `evalkit.yaml`.

## Terms

- **Agent settings:** the harness URL (none means code-driven), trajectory
  source (`atif` or `otel`) and repo URL, plus these settings:
  - max concurrent runs
  - trajectory wait
  - run timeout
  - poll interval
  - stop grace
  - `provides`
- **Remote evaluator:** a client-hosted HTTP endpoint implementing the Custom
  Evaluator API. Its kind is `score` or `gauge`. Its settings are an endpoint
  and a timeout. On the wire, a `score` evaluator's request carries
  `kind: "evaluator"`.
- **Mapping:** the per-agent document that turns spans into a trajectory,
  including `answer` and `exclude_spans` (flow 13). Every OTel agent has its
  own. `gen_ai`, `openinference` and one preset per popular framework ship
  in the package as starting points (`evalkit traces mapping presets`).
- **Stored key:** an API key saved in the database, encrypted with the
  server's `encryption_key`. Shared agents, shared remote evaluators, LLM
  providers and trace sources have one. It is write-only: reads show
  `has_api_key`.
- **LLM provider:** an endpoint evalkit may call: a name, a base URL, an API
  type (the LiteLLM provider to call it as, `openai` by default) and a stored
  key. Today only judges use providers. The server calls
  it for server runs, and for local and SDK runs whose judge is served by an LLM provider configured on the server.
- **Default judge:** the judge (LLM provider, model, effort, max tokens,
  sampling parameters) an experiment uses when it does not set its own. Set by
  an admin; it names the provider by its name.
- **Credentials map:** a `credentials:` section in `evalkit.yaml`, used by local
  runs and SDK runs. It maps an agent or evaluator reference to `env:NAME`, and
  the CLI's credential registry looks keys up in it. A judge's key is never
  here: a run that brings its own judge passes the key with the run.
  - In `evalkit.yaml` a bare name means your personal workspace.
  - The keys come from the environment.

```yaml
credentials:
  agents: {myagent: env:MYAGENT_KEY}
  evaluators: {citation_check: env:CITATION_KEY}
```

## Sequence

```mermaid
sequenceDiagram
  actor D as Developer / Writer
  actor A as Admin
  participant CLI
  participant UI
  participant SDK
  participant S as evalkit server
  participant H as Harness

  D->>CLI: evalkit agents create research-agent --workspace dev --harness-url https://… --api-key-env KEY
  CLI->>S: create agent in @dev (key read from the writer's env, stored encrypted)
  S-->>CLI: research-agent@dev
  D->>UI: Agents → research-agent@dev → Edit (timeouts, concurrency, repo URL)
  UI->>S: update agent settings
  D->>CLI: evalkit agents create myagent --trajectory-source otel --mapping gen_ai
  CLI->>S: create code-driven agent myagent@<me> with mapping v1 active
  D->>CLI: evalkit evaluators create compliance --workspace dev --endpoint https://… --api-key-env KEY
  CLI->>S: create remote evaluator in @dev (key stored encrypted)
  A->>CLI: evalkit trace-sources create phoenix --url … --api-key-env PHX_KEY
  CLI->>S: create trace source (key read from the admin's env, stored encrypted)
  A->>CLI: evalkit llm-providers create openai --base-url https://… --api-key-env OPENAI_API_KEY
  CLI->>S: create LLM provider (key stored encrypted)
  A->>CLI: evalkit judge-default set --provider openai --model gpt-5
  CLI->>S: PUT default judge
  D->>SDK: run_experiment(dataset="finance", agent="myagent", task=…)
  SDK->>S: look up myagent@<me>
  S-->>SDK: agent record
  D->>CLI: evalkit run finance@dev --agent research-agent@dev
  CLI->>S: start server run
  alt no stored key
    S-->>CLI: experiment created, warnings: [no stored key …]
    S->>H: harness call without x-api-key
  else
    S->>H: harness call, x-api-key from the stored key of research-agent@dev
  end
```

## Expected outcomes

- **Agents:**
  - **`agents create NAME [--workspace WS]`:** creates the agent in WS, or in
    your personal workspace by default.
    - `--harness-url` makes it harness-driven. Without it, the agent is
      code-driven (SDK runs only).
    - `--trajectory-source otel` requires `--mapping`, a preset name or a
      mapping JSON file, which becomes the agent's first active mapping (v1).
    - Optional: repo URL and the agent settings above (`--provides key=true|false`
      is repeatable).
    - `--api-key-env NAME` reads the key from an env var and stores it. Shared
      workspaces only: the API refuses a key for a personal agent, whose key
      lives in `evalkit.yaml`.
  - **`agents edit|show|list|archive|restore`:** edit settings
    (`--api-key-env NAME` or `--clear-api-key` on edit), show one agent (a
    shared one prints `api key  set|not set`),
    list agents (`--workspace`, `--archived`), archive, restore. Archived
    agents don't run; their runs and trajectories stay browsable.
  - Switching an agent to `otel` needs a mapping, passed with `--mapping` or
    already active.
- **Remote evaluators:**
  - **`evaluators create|edit|show|list|archive|restore`:** the same pattern,
    with kind `score` or `gauge`, endpoint, timeout (default 120 s), and
    `--api-key-env NAME` (`--clear-api-key` on edit) for shared evaluators.
  - Cases name evaluators by name.
  - At run time evalkit uses the evaluators of the **agent's** workspace. A
    server run of `research-agent@dev` uses `@dev`'s evaluators. A local run of
    `myagent@akshat` uses `@akshat`'s, whose endpoints may be on localhost.
  - Each experiment records the remote evaluators' settings at start, so old
    results still show what scored them after an evaluator changes or is
    archived.
- **Trace sources:**
  - **`trace-sources create|edit|list|archive`:** admin only. The provider
    defaults to `phoenix`. `--api-key-env NAME` reads the key from an env var on
    the admin's machine.
  - The key is stored encrypted and never returned. `list` shows name, provider
    and URL.
  - Flow 14 uses them via `--source`.
- **LLM providers and the default judge:** admin only.
  - **`llm-providers create <name> --base-url URL [--api-type T] [--api-key-env NAME]`**,
    **`edit <name> [--base-url URL] [--api-type T] [--api-key-env NAME | --clear-api-key]`**,
    **`list|show|archive|restore`**. The API type defaults to `openai`.
  - **`judge-default show`** and **`judge-default set --provider <name> --model M
    [--effort E] [--max-tokens N] [--param key=value ...]`**. `set` replaces the
    whole default judge: an option left out is not sent to the model.
    `GET /api/judge-default` returns 404 until one is set.
  - A judge names an active LLM provider by name; server runs refuse a judge
    with a base URL.
  - Changing a provider's base URL is allowed even when it is the default
    judge's provider; the default judge follows it by name. Archiving the
    default judge's provider is refused.
- **URLs:** writers and admins set every URL the server calls. Changing a URL
  clears the stored key unless the same request sets a new one. Every URL field
  and flag shows: "Check this URL before saving. The server at this address
  receives the API key you enter here and the data evalkit sends it: cases,
  answers and trajectories." The server refuses an endpoint that resolves to a
  loopback, private, link-local or other non-public address (or does not
  resolve) with 400, unless its config sets `allow_private_endpoints: true` or
  lists the endpoint's origin in `trusted_endpoints`. An LLM provider passes
  too when its base URL is listed in `trusted_llm_endpoints`; that list never
  lets an agent, evaluator or trace source through. The same rule runs again
  on every connection the server opens to a tenant's URL (harness, trace
  source, remote evaluator, judge): the server looks the host up, refuses with
  the same 400 text if any address is not public, and connects to the address
  it checked. A host that resolves to another address after it was saved is
  refused there too. The judge reaches a host listed in
  `trusted_llm_endpoints` only at a managed provider's exact base URL; any
  other base URL on that host is refused before the call.
- **Managed LLM providers:** a provider whose base URL is in
  `trusted_llm_endpoints` is managed by the server. `GET /api/llm-providers`
  and every other provider response show it with `"managed": true` and
  `"base_url": null`; `evalkit llm-providers list` and `show` print `managed`
  in place of the URL, and the LLM providers page shows "Managed by the
  server" with its edit button off. An admin who creates a provider at a
  managed base URL gets the same 400 as for any private address, so the answer
  doesn't confirm a guess. Changing a managed provider's base URL, API type or key gets 403
  `<name> is managed by the server; its address, API type and key can't be
  changed`. Archive and restore work as for any provider.
- **`db rekey --config … --old-key-env … --new-key-env …`:** re-encrypts every
  stored key (agents, evaluators, LLM providers, trace sources) after the
  server's `encryption_key` changes. It talks to the database directly and
  needs the `evalkit[server]` extra.
- **The UI** offers the same create and edit forms. Reads are open to every
  user. A missing agent shows a 404 linking to the agents list.
- **Who drives a run:**
  - A shared agent with a harness URL is driven by the server.
  - Your own agent with a harness URL is driven by your CLI.
  - A code-driven agent is driven by the SDK.
- **Who may start a run or a harness check:** any user may use a shared agent
  and only the owner a personal one. An experiment that lands in a shared
  workspace also needs a `writer` or `reviewer` role there, or admin.
- **The SDK** names agents by string. `run_experiment(agent="myagent")` uses
  `myagent@<you>`, and the agent must already exist.
- **Keys:**
  - Server runs use stored keys. Local and SDK runs look keys up in
    `evalkit.yaml` and the environment.
  - There's no shared fallback key.
  - **No stored key (server run):** the run goes ahead without the key header.
    The create, resume or evaluate response carries `warnings: […]`, also
    logged. A harness or evaluator that needs a key then answers 401.
  - **No `credentials` entry (local run):** the CLI prints one line per agent or
    evaluator, e.g. `no credentials.agents entry for <ref> in evalkit.yaml;
    calling the harness without x-api-key`, and sends no key header.
  - **A local run that brings its own judge (`--judge-base-url`) without
    `--judge-api-key-env`:** refused before it starts. A judge served by an
    LLM provider configured on the server needs no key on the machine: the
    server judges with its stored key.
- **Nothing creates an agent implicitly:** not experiment creation,
  `tokens create --agent`, or an OTel export.

## Error cases

- **No write permission on the target workspace:** 403 `you cannot write to
  @<ws>`. That's `writer` or admin for shared workspaces, the owner for
  personal ones.
- **An API key for a personal agent or evaluator:** 400 `personal agents and
  evaluators read their key from evalkit.yaml`.
- **A URL with no host, a scheme other than http or https, or a port outside
  1 to 65535:** 400 `<url> has no host; a URL looks like https://host/path`
  (or the scheme or port message), in every workspace. A trace source or LLM
  provider whose stored URL fails it names itself and the edit command, e.g.
  `trace source phx (an admin fixes it with evalkit trace-sources edit phx
  --url <url>): https:/phx has no host; ...`.
- **An endpoint on a private or unresolvable address, or at a managed base
  URL:** 400 `<url> is not a public address; the operator can allow it with
  allow_private_endpoints: true or trusted_endpoints`. The answer is the same
  in every case and names no resolved address, so it can't be used to map
  internal host names.
- **An unsafe judge model or trace project:** `PUT /api/judge-default` or an
  experiment whose judge model has a space, a control character, `?`, `#`,
  `%`, `\` or an empty, `.` or `..` part between `/`: 400 `judge model '<m>'
  has …`. An agent whose settings name a Phoenix trace source and a `project` with a control character,
  `/`, `\`, `?`, `#` or `%`, or that is `.` or `..`: 400 `trace project '<p>'
  …`. A stored judge model that fails the check fails the evaluation without
  calling the judge.
- **A judge names an unknown provider:** 400 `<name> is not a registered LLM
  provider; registered: …`. A server run's judge with a base URL: 400 `the
  server judges with a registered LLM provider, not a base_url …`. No judge
  and no default while a selected case uses a judge-using evaluator: 400
  `no judge: … has no default judge; …`.
- **A remote evaluator named like a built-in (`answer_rubrics`, …):** 400
  `<name> is a built-in evaluator, available in every workspace; pick another
  name`.
- **Agent or evaluator name already exists in that workspace:** 409.
- **Unknown agent in `run`, `harness check`, `tokens create`, an OTel export or
  the SDK:** 404 `unknown agent: <ref> — create it with evalkit agents create`.
  Unknown evaluators say `create it with evalkit evaluators create`.
- **`--trajectory-source otel` without `--mapping`:** 400 `otel agents need a
  mapping`. A mapping on an `atif` agent: 400 `only otel agents take a mapping`.
- **Invalid settings** (e.g. `provides` on a harness agent without OTel
  traces): 400 naming the field.
- **Trace source, LLM provider or `judge-default set` commands by a non-admin:**
  403.
- **Running an archived agent:** 409 `agent <ref> is archived`.
- **A stored key with no `encryption_key` configured:** 400
  `encryption_key is not configured`. If stored keys exist and the key is
  unset, the server refuses to start.
