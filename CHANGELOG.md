# Changelog

## Unreleased

### Before you upgrade

- **Server:** Run `evalkit db upgrade` before the server starts: migration
  `0029` adds the `tracing_tokens` table, `0030` adds `user_id`, `org_id`
  and `session_started_at` to `agent_runs`, `0031` adds the nullable
  `case_versions.conversation` column and `0032` the nullable
  `conversation` and `invalid_reason` columns of `experiment_runs`.
- **Harness API:** For a harness with several runs per session, `created_at` in
  `GET /runs` must be the run's own creation time. One that sends the
  session's instead has later runs missed. Send the session's as the new
  optional `session_started_at`.
- **Server:** App runs stored before this release have no user, org or session
  start, so the session date filters go by the run's own time for them. To
  fill them in, set "Store app runs since" on the agent to an earlier time
  (`evalkit agents edit <agent> --app-runs-since <time>`): the next passes go
  back over those runs. It does not score them again.
- **CLI:** `evalkit tokens create --agent` is gone and `POST /api/tokens`
  answers 410. Mint a tracing token instead:
  `evalkit tokens create --workspace <workspace> --name <name>`. Agent tokens
  minted before keep exporting; `evalkit tokens list --legacy` lists them and
  `evalkit tokens revoke <id> --legacy` revokes them. They will be removed in
  a later release.
- **SDK:** Upgrade the server before the SDK: the new SDK exports spans
  that name no agent, and an older server answers such a batch with 400.
- **Extending evalkit:** A package that mints agent tokens with
  `POST /api/tokens` gets 410. Mint tracing tokens with
  `POST /api/workspaces/{ws}/tracing-tokens` (body `name`, optional
  `description`) and list or revoke them under the same path.
- **SDK:** `messages` is now a task parameter. A task whose only parameter
  is named `messages` gets the conversation messages instead of the case
  input; rename the parameter to keep getting the input.
- **Extending evalkit:** Add `styles.css` to your extensions folder; an empty
  file will do, and `vite build` fails without it. evalkit's stylesheet
  imports it after Tailwind, shadcn's variants and the fonts, so the
  package's own CSS, such as a component library's `@source` and `@theme`
  rules, goes there and joins evalkit's Tailwind build.

### Features

- **Evaluators:** Cases can describe a conversation: a `conversation` block
  makes evalkit play the user over several turns in one session.
  `conversation.user.mode` is `scripted` (`input.question`, then each of
  `conversation.user.turns`, capped by `max_turns` or the suite's
  `defaults.max_turns`) or `golden` (a fixed `conversation.history`, then
  the agent answers `input.question` once). `evalkit lint` checks conversation cases
  (`E-CONVERSATION-*`, `W-CONVERSATION-*`, `W-SIM-NO-STOP`). SDK runs hold the
  conversation: the task gets the conversation so far in a new `messages`
  parameter and `metadata["turn"]`, every call shares one session id, a
  `RunResult(ended=True)` ends the conversation, and the run stores it in its
  `conversation` field. A trajectory read from the session's spans waits for
  the last turn's spans, and is split into turns by the user messages and
  the agent's replies it holds, then by time. When the timestamps show that the
  agent's clock is off, it is corrected by when each reply was written and
  received. An agent step read from spans holds when its model call ended, in
  `extra.ended_at`. An SDK agent that pushes the whole
  session's trajectory on every call declares `provides.session_trajectory`,
  and the run keeps the last one instead of joining them. `run_experiment` raises `TypeError` when a
  dataset has conversation cases and the task has no `messages` parameter.
  Harness runs hold the conversation when the harness declares
  `accepts.conversation` (see the Harness API entry below). Other harness
  agents, and harness agents whose trajectories come from traces, skip
  conversation cases: `evalkit run` prints a "skipped N conversation
  case(s)" line, and `POST /api/experiments` lists them in
  `dropped_conversation_cases`. Golden conversation cases run only in SDK
  runs; harness runs skip them and list them in
  `dropped_golden_conversation_cases`. When nothing is left to run, the 400
  names each reason with the same lines.

- **Evaluators:** Conversation cases take two more user modes: `simulated`
  (an LLM plays the user after `input.question`) and `hybrid` (it takes over
  after the scripted `conversation.user.turns`). The user's hidden scenario
  is `conversation.user.goal` (required), `persona`, `known`, `unknown`,
  `constraints` and `difficulty`; `conversation.success_condition` says when
  the user is done. Both modes need `max_turns`, on the case or from
  `defaults.max_turns`; `scripted` and `golden` cases refuse the new fields.
  The simulated user calls the experiment's judge; `evalkit run
  --simulator-model/--simulator-temperature/--simulator-seed`,
  `run_experiment(simulator=Simulator(...))` and `simulator` on
  `POST /api/experiments` play it with other settings, for a new experiment
  only. A dataset with simulated or hybrid cases needs a judge, and a
  local or SDK run of one needs a judge you bring: with a provider judge the
  server answers 400. Each run stores what the simulated user cost under
  `conversation.simulator` (model, prompt hash, calls, retries,
  tokens, `cost_usd`), and the new gauge `gauge_conversation_judge_cost_usd` reads it.
  The simulated user reads the conversation in full up to 300,000 characters;
  past that, long messages lose their middle, then the oldest are left out,
  and `conversation.notes` says so.
  A conversation ends with `ended_by` `user_done`, `transfer` or
  `out_of_scope` when the simulated user stops it. When the simulated user
  breaks its rules twice in a row or the judge call fails, the run is
  invalid with "simulated user failed: …" and `ended_by` `simulator_error`. A dry run
  (`run_experiment(dry_run=True)`) skips simulated and hybrid cases.

- **Evaluators:** A judge can end a conversation case early. With
  `conversation.success_condition`, it ends a simulated or hybrid
  conversation with `ended_by` `goal_met` once the goal is reached. With
  `conversation.stop_on_stuck: true`, it ends one with `ended_by`
  `agent_stuck` when the agent's last reply failed the user message it
  answered. `conversation.expect` (`{N: "what reply N must do"}`) checks the
  reply to scripted user message N only (a simulated case scripts only
  message 1, `input.question`); a key past the script or
  `max_turns` is refused, and `evalkit lint` warns
  `W-CONVERSATION-EXPECT-LAST-TURN` when every key is on the last message.
  `golden` cases refuse both fields. An early end leaves the run `completed`
  and scored, with the judge's reason in the run's `conversation.reason` and
  its usage in `conversation.stop_judge`. A failed judge call makes
  the run invalid with "stop judge failed: …" and `ended_by`
  `stop_judge_error`. The stop judge reads the earlier conversation like the
  simulated user does, and the message and reply it checks in full up to
  50,000 characters each; `conversation.notes` says when it was cut.
  These cases need a judge, a local or SDK run of one needs a judge you
  bring, and a dry run skips them. `gauge_conversation_judge_cost_usd` adds
  the stop judge's cost to the simulated user's.

- **Server:** An agent can declare the tools through which it talks to the
  user: `provides.user_input_tools` (tools that ask the user and return the
  answer) and `provides.shown_content_tools` (tools that show the user
  content outside the reply, such as a card). A harness declares them in
  `GET /capabilities`; a code-driven or `otel` agent in its settings
  (`evalkit agents create|edit --provides user_input_tools=a,b`, or
  `provides` in `PATCH /api/agents/{ref}`). Conversation scoring then counts
  each call's arguments as text shown to the user in that turn, and the
  answer to a user-input tool as the user's next message, which opens a new
  turn. A tool name that is empty, padded with spaces, listed twice, or in
  both lists is refused.

- **Evaluators:** a run's `conversation` also holds `turn_started_at` and
  `turn_wall_ms` for each turn, and a joined trajectory's `extra` records
  where each turn starts, so scores can say in which turn something happened.

- **Evaluators:** A judge call that cannot connect is tried once more, and a
  judge that answers it is busy (429 or 529) is asked again after 20 seconds.
  A call that times out after 300 seconds, or gets any other error, is not
  tried again.

- **Evaluators:** In a conversation case, `answer_rubrics` and
  `presentation_judge` read everything the agent showed the user (without
  `conversation.history`) instead of the last reply. A fact is `incorrect`
  when the agent also gives a different value for it, or corrects a wrong one
  only after the user questioned it; a value only the user stated does not
  count. A rubric about something the user never asked is `not_exercised` and
  left out of the score. One rubric that is not met fails the run:
  `answer_rubric_score` is then capped at 0.79.

- **Evaluators:** `trajectory_rubrics` grades a conversation turn by turn.
  One unmet rubric fails the run: `trajectory_rubric_score` is 1 when every
  rubric is met, else the share met, capped at 0.79. A rubric about how to
  react to something is checked on every occasion it came up. One about
  something that never came up is `not_exercised` and left out of the score.
  `conversation.success_condition` and `conversation.expect` are graded as
  rubrics too. Every verdict names the turn or step. An agent that shares no
  trajectory is graded on its messages. A conversation over 400,000
  characters is read with tools, which needs a judge that supports tool
  calling. Other cases are scored as before.

- **Evaluators:** A trajectory rubric can be a mapping with `importance`:
  `minor` is reported and never fails a conversation; `critical` makes a
  conversation in which it never came up `not_tested`. Such a run gets no
  score, counts as neither passed nor failed, and is counted in the
  scorecard's `not_tested_runs`. Runs flagged by `simulator_fidelity` are
  also left out of pass^k. `evalkit lint` adds `W-CONVERSATION-GOAL-UNSCORED`
  and `W-IMPORTANCE-ONE-TURN`.

- **Evaluators:** `claim_grounding` (`evaluators.conversation.claim_grounding:
  {}`) checks every figure and link the agent gave in a conversation against
  the tool results and user messages it had by that turn, so a false figure
  that no rubric mentions is seen. One that they contradict, or that comes from
  nowhere, is confirmed by a second judge call and labels the run `flag`. Each
  turn's call reads the conversation up to it, with the tool results of earlier
  turns cut to 2,000 characters; claims that this leaves unsettled are read
  again with the results in full. One run sends the judge at most 3 million
  characters, and turns past that are listed in `turns_not_checked`. A
  claim that could not be decided is counted in `not_checked` and left out of
  the score. The score is in no bucket and never makes a case failing. The
  scorecard's
  `ungrounded_runs`, the run summary and the experiment page count those
  conversations. An error of `claim_grounding` or `simulator_fidelity` no
  longer leaves a run out of pass^k.

- **Evaluators:** In a conversation, `tool_trajectory_match` and
  `required_tools_called` no longer count a call that returned an error
  (`extra.is_error`). Other cases are scored as before.

- **Evaluators:** A run can be invalid: evalkit's own judge failed while
  playing the user or checking a turn, so the failure says nothing about the
  agent. The run is stored as `cancelled`, and its new `invalid_reason` field
  says what failed. An invalid run is not scored and not counted as errored,
  and `evalkit run --resume` runs it again. `GET /api/experiments/{id}/runs`,
  the index `evalkit runs pull` writes, the MCP tool `get_experiment_runs`
  and the SDK's `RunSummary` have the field.

- **Evaluators:** Invalid runs are counted where errored cases are. The
  scorecard has `invalid_runs` and `total_runs` (and `invalid_runs` per case),
  experiment progress has `invalid_runs`, `evalkit status`, `evalkit
  experiments list` and the run summary say "N runs invalid", and the
  experiment page notes them and the run page shows an invalid run's reason.
  A case is errored when every run that is not invalid errored.

- **Evaluators:** An experiment run with two or more repetitions reports
  reliability: `pass^1`, the share of runs that passed (every bucketed score at
  least 0.80), with a 95% Wilson interval; `pass^k`, the chance that k fresh
  runs of a case all pass, for k the most counted runs any case has; and
  P90–P10, how far one case's score moves between the runs that did not
  error. Errored runs count as failures; invalid runs, unfinished runs and
  runs a judge failed to score are left out. The report's `reliability`
  field holds it, `evalkit run`'s summary prints a `reliability:` line, and the
  experiment page shows it under the bucket cards.

- **Evaluators:** `simulator_fidelity` (`evaluators.conversation.simulator_fidelity:
  {}`) checks that the simulated user of a `simulated` or `hybrid` case kept to
  its scenario: persona, no leaked goal, never playing the assistant,
  constraints held, only facts from `known`, and, when it ended the
  conversation itself, no part of its goal left unasked. A lapse the assistant
  asked for counts as held. The score is in no bucket and never makes a case failing;
  a run scored below 1.0 is flagged, and the scorecard's `flagged_runs`, the
  run summary and the experiment page count the flagged conversations, whose
  scores are kept. `evalkit lint` warns (`W-SIM-NO-FIDELITY`) on a simulated
  case without it.

- **Server:** The Harness API takes conversations. A harness that declares
  `accepts.conversation` gets each user turn as its own `POST /runs` with
  `conversation: {session_id, messages}` (the dialogue so far, ending with the
  user turn) and `metadata.turn`, and answers with `{run_id, session_id}`.
  `GET /runs/{id}` may set `conversation_ended`, and
  `provides.session_trajectory` says a turn's trajectory holds the whole
  session. Harnesses that declare neither are sent nothing new. Server runs
  and `evalkit run` drive such a harness through each conversation case and
  store it as one eval run: under the last turn's run id and the session id,
  with the last turn's workspace and artifacts, the turns' trajectories
  joined into one (or the last turn's, with `session_trajectory`), and the
  conversation in the run's `conversation`. A session id that another eval run
  already used fails the run, and a turn on another model than the first is
  noted in `conversation.notes` without failing it. Each turn stops at
  `run_timeout_seconds` and the whole conversation at the agent's new
  `conversation_timeout_seconds` setting (default 3600, at least 1), set
  with `evalkit agents create|edit --conversation-timeout` or in the web UI's
  agent form.
- **CLI:** `evalkit harness check` sends two user turns in one session to a
  harness that declares `accepts.conversation`, and reports a `conversation`
  row: it fails when the session id is missing or changes, a run id is reused
  or a turn does not complete, and warns when the model changes between turns
  or a declared session trajectory misses a turn.

- **Runs:** `--session-since` and `--session-until` on `evalkit runs list` and
  `runs pull` (`session_since`/`session_until` in the API,
  `session_start_date`/`session_end_date` in the MCP tools `find_runs` and
  `get_run_stats`) filter by when a run's session started. `--since` and
  `--until` go by the session's newest run that evalkit has stored or the
  harness lists in the window. evalkit stores no app runs of a personal agent,
  so there a session can show in every window it had a run in.
- **Tracing:** Tracing tokens: one collector token per workspace, so one
  deployment exports spans for all its agents with one token. Each span
  names its agent with `evalkit.agent` (a bare name is an agent of the
  token's workspace). A token has a name and an optional description, reads
  `ekt_<tenant>_<workspace>_<secret>` (`ekt_default_dev_…` on a
  single-tenant server; the tenant and workspace are only for people), shows
  in lists up to its first 8 secret characters, never expires, and works only on
  `/api/otel/v1/traces`. Writers of the workspace mint and revoke them, any
  writer may revoke any of them, and a token outlives its creator. Endpoints:
  `GET`/`POST /api/workspaces/{ws}/tracing-tokens` and
  `DELETE /api/workspaces/{ws}/tracing-tokens/{id}`. CLI:
  `evalkit tokens create|list|revoke --workspace`.
- **Tracing:** A single LLM call is a run. A batch whose spans name no agent
  no longer gets 400: the collector stores them under an auto agent named
  `<service.name>:<LLM span name>` from the trace's earliest LLM span
  (`unknown` for a missing part, e.g.
  `my-app:chat gpt-4o`), which it creates on the first batch in the tracing
  token's workspace, or in your personal workspace for a login token, with
  the `openinference` or `gen_ai` mapping preset, whichever reads one of
  the spans as an LLM call (`openinference` first).
  From traces that name no agent, evalkit takes only LLM, agent and RAG
  spans (`openinference.span.kind`, `gen_ai.*` or `llm.*` attributes); name
  the agent to send HTTP, database or other spans. Only a trace with an LLM
  span gets an auto agent; a trace an agent already holds goes to that
  agent. The collector refuses every other span that names no agent through
  OTLP partial success (`rejected_spans`, `error_message`): the batch still
  answers 200 and its other spans are stored. Spans that would go to an archived auto agent are refused the
  same way; a named archived agent still gets 409. Once a trace has settled, the app-run pass gives a trace with no
  session id on any span and an LLM span its trace id as session id, and
  stores the call as an app run with its trajectory and gauges. This covers
  a lone LLM call, an LLM call under an HTTP request span (`POST /chat` >
  `ChatCompletion`), spans that arrive in any order or across import pages,
  and an LLM span whose parent never arrives. Until then the trace shows
  under "no session" on the Runs page.
- **Tracing:** Named agents get the same session rule. Under an agent that
  already exists, a settled trace with no session id and an LLM span is now
  its own app run, and its trace id becomes the session of all its spans.
  Before, those spans stayed without a session and the app-run pass skipped
  them. Traces without an LLM span, and traces with a session id on any
  span, keep their sessions.
- **Web UI:** Settings → Workspace → Tracing tokens lists the workspace's
  tokens and lets writers create and revoke them. A new token is shown once,
  with the OpenTelemetry environment variables and the SDK lines to use it.
- **SDK:** `tracing.agent(name)` tags every span started inside the block
  with its agent, so one process can trace several agents.
  `tracing.register()`, `tracing.processor()`, `tracing.exporter()` and
  `tracing.headers()` take the agent as optional; without one, spans that
  name no agent are exported as they are. A span takes its parent span's
  agent. `run_experiment` names the experiment's agent on the `evalkit.run`
  span of each case when no `tracing.agent` block is open, so the task's
  spans reach that agent. When `EVALKIT_OTEL_TOKEN` is not set, the
  SDK reads the token from `OTEL_EXPORTER_OTLP_TRACES_HEADERS`
  (`Authorization=Bearer%20<token>`) and the endpoint from
  `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`; it needs both (the plain
  `OTEL_EXPORTER_OTLP_*` names work too).
- **Extending evalkit:** `UiExtensions` takes `workspaceSettings`, optional:
  Settings pages listed in the Workspace section after the workspace's own,
  at `/settings/<name>`, for everyone who can open Settings. Names are
  claimed after `accountSettings` and before `organizationSettings`.
- **Extending evalkit:** `useTheme` also returns `choice` (`system`,
  `light` or `dark`, a `ThemeChoice`) and `setChoice`.
- **Web UI:** The account menu offers System, Light and Dark instead of a
  Dark mode or Light mode item. Everyone starts on System, which follows the
  operating system's setting as it changes, including people who switched
  theme in an earlier version; a theme picked from the menu is kept.

### Improvements

- **Web UI:** The Case tab of a conversation run shows the whole
  conversation, turn by turn, instead of the first question beside the last
  answer. Each user message says whether it came from the case or from the
  simulated user, and the tab shows why the conversation ended and what the
  simulated user was told. The `gauge_turns` reading is labelled "agent steps",
  since it counts the agent's steps and not the turns of the conversation.
- **Web UI:** The page of a conversation case in a dataset shows the whole
  conversation of the case's latest run, with a link to that run, instead of
  only the first question. A case that has not run, or that changed since its
  latest run, shows the messages written in the case. The page, and a run's
  Case tab, also show what `conversation.expect` asks of each reply and
  whether `stop_on_stuck` is set. The page loads only its own case:
  `GET /api/experiments/{id}/runs` and `/cases` take an optional `case_id`.
- **Web UI:** Settings pages sit in a centred column, with each page's title
  and buttons at the top of the column instead of a bar across the page.
- **Web UI:** Settings has an App settings section for admins, with
  Workspaces, LLM providers and Trace sources, which were under Organization.
  Organization keeps Users and the pages a package adds. The sections are now
  in the order Account, Organization, App settings, Workspace, so Settings
  opens on Users for an admin when no package adds an Account page. Page
  addresses are unchanged.
- **Docs:** The eval-driven-development skill's findings carry `type`
  (`incorrect`, `incomplete`, `inefficient`, `presentation` or `security`)
  and `severity` (`high` or `low`) in place of `verdict`. The failures in a
  run analysis carry `type` in place of `kind`. Surface kinds drop `mcp` (a
  tool is `tool` however it is served) and gain `infra`, `network` and
  `llm-provider`. A surface is now defined as where a problem's root cause
  is; the fix usually lands there. Anything that reads a finding's `verdict`
  or a failure's `kind` from the skill's output must switch to `severity` and
  `type`.

### Fixes

- **Server:** Fixed stored app runs and the runs browser's app list showing
  other runs of an eval run's session as app runs, for a harness that keeps
  several runs in one session. Every run of an eval run's session is now left
  out, and recording an eval run removes the app runs already stored for its
  session. `evalkit runs list` and `evalkit runs pull` follow the same rule for
  a personal agent, also when the scored run itself is outside
  `--since`/`--until` or no longer on the harness. `GET /api/agents/{agent}/runs`
  takes repeated `session_id` parameters and answers `eval_sessions`, the ones
  that belong to eval runs.
- **Server:** Fixed `POST /api/agents/{agent}/check` answering 500 when the
  check of a slow harness took longer than 120 seconds; it now answers 504 and
  names `evalkit harness check`, which has no limit.

- **Server:** Fixed stored app runs losing the `user_id` and `org_id` their
  harness lists. They are stored with the run, shown, and used by the user and
  org filters, also while the harness is unreachable. Runs stored before this
  show them when the harness still lists the run.
- **Server:** Fixed a session being listed twice, once as stored and once from
  the harness, when it had a newer run than the stored one.
- **Server:** Fixed `evalkit serve` dropping evalkit's INFO logs, such as the
  app-run pass of its embedded worker: every CLI command set the root logger
  to WARNING and `serve` never raised it. The `evalkit` loggers now log at
  INFO with timestamps; libraries such as `httpx` stay at WARNING.
- **Evaluators:** Fixed small costs reading 0. `gauge_agent_cost_usd` and
  `gauge_judge_cost_usd` were rounded to 4 decimals, so one cheap call (21
  tokens in and 3 out on `gpt-4o-mini`) read $0; they now keep 10 decimals.
  The web UI shows a cost under $0.01 with two significant digits
  (`$0.0000053`) on the run page, the trajectory and the scorecards,
  instead of `$0.0000`.
- **Web UI:** Switching workspace while on one of the workspace's Settings
  pages opens that page afresh for the new workspace. Before, a form or
  dialog opened for the old workspace stayed open, with what had been typed
  into it.
- **Web UI:** In dark mode, checkboxes, text fields, selects and switches
  show on a muted or highlighted row. Their outline was the same gray as the
  row, so an unticked checkbox on a striped table row couldn't be seen.

## 0.11.0

_Released 2026-12-09._ A server can offer its own LLM gateway to every tenant
as a managed provider, and evalkit now checks the values that end up in the
paths of the requests it sends.

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.11.0;
  a 0.10 CLI refuses every other command against it.
- **Server:** A judge model or a Phoenix trace `project` that could leave its
  URL path is now refused (see Fixes). A default judge or experiment judge
  saved earlier with such a model fails its evaluations without calling the
  judge, and an agent saved with such a Phoenix project is refused when an
  import starts. Set a new model or project on any you find.

### Features

- **Server:** New config key `trusted_llm_endpoints`: exact LLM provider base
  URLs the server offers to every tenant as managed providers, such as its own
  LLM gateway. Only a provider at exactly one of these base URLs passes the
  address check; agents, remote evaluators, trace sources and other paths on
  that host are checked as usual, and `trusted_endpoints` is unchanged. The
  API, CLI and web UI show a managed provider with `managed: true` and no base
  URL. Creating a provider at a managed base URL gets the same 400 as a
  private address, and changing a managed provider's base URL, API type or
  key answers 403.

### Improvements

- **Server:** A URL on a private address and a URL whose host doesn't resolve
  now get one answer, 400 `<url> is not a public address; ...`, which names no
  resolved address. Before, the two answers told internal host names that
  exist from ones that don't, and showed their addresses.
- **Evaluators:** A judge error no longer shows the judge's base URL; it reads
  `<base URL>` in its place.

### Fixes

- **Server:** Fixed a judge model or a Phoenix trace `project` steering the
  server's requests to another path. `PUT /api/judge-default` and
  `POST /api/experiments` refuse (400) a judge model with a space, a control
  character, `?`, `#`, `%`, `\`, or an empty, `.` or `..` part between `/`.
  Agent create and edit, and trace import start, refuse a Phoenix project with
  a control character, `/`, `\`, `?`, `#` or `%`, or one that is `.` or `..`,
  and the Phoenix import escapes the project as one path segment. Langfuse
  projects are never in a URL, so any name still goes.
- **Server:** Fixed scoring a local run's evaluators on the server
  (`POST /api/experiment-runs/{id}/server-evaluations/{name}`) calling the
  judge provider without checking its address. It now refuses a private
  address (400), like a server run.
- **CLI:** Fixed `evalkit login` printing a Python traceback when the server's
  version is incompatible with the CLI's, or when the server cannot be
  reached. It now prints the one-line error, such as
  ``evalkit 0.10.0 cannot talk to server 0.11.0: run `evalkit update --server <url>` ``,
  and exits 1.

## 0.10.0

_Released 2026-12-01._ The server now stores app runs on a schedule, for
agents that send traces and for shared harness agents, through a new job
queue. The judge calls its model through LiteLLM, so it works with more
providers, and packages that extend evalkit can add MCP tools, run-page
sidebar sections, tables and jobs of their own.

### Before you upgrade

- **CLI:** Run `evalkit update --server <url>` once the server is on 0.10.0;
  a 0.9 CLI refuses every other command against it.
- **Server:** Stop the server, then run `evalkit db upgrade` (migrations 0024
  to 0028). It also creates the job queue's tables (`procrastinate_*`), which
  need Postgres 13 or later. Migration 0024 builds an index on
  `spans (agent_id, received_at)` without blocking writes; if that build is
  interrupted, run `evalkit db upgrade` again. It then moves every evaluation
  from its experiment run to that run's agent run, holding exclusive locks on
  `agents`, `agent_runs` and `evaluations` while it does, so a server left
  running cannot read or write them.
- **Server:** After migration 0028 an older server can no longer read the
  default judge or experiments saved by this one, so roll back the database
  with the server. Existing LLM providers get the API type `openai`.
- **Server:** `evalkit serve` now runs a job worker in its own process and
  opens 5 more Postgres connections for it at the defaults
  (`worker.concurrency + 3`). Finished jobs stay in `procrastinate_jobs` for
  7 days (`worker.delete_jobs`, `worker.job_retention_hours`).
- **Server:** A harness of a shared agent that lists its runs
  (`provides.run_listing`) must apply `until` on `GET /runs` and return only
  runs created before it. The server stores no app runs of a harness that
  ignores it once more than 10,000 runs wait to be stored.
- **Server:** `POST /api/datasets/{ref}/cases/{case_id}/review` returns
  `promoted_to` as `{"target": "finance@prod", "cases": ["case-1"]}` instead
  of the target name, plus `removed_from` in the same shape. Update any
  client that reads `promoted_to`.
- **Evaluators:** A judge's `reasoning_effort` and `max_tokens` are now unset
  by default and sent only when set (they were `high` and `32768`), and
  `evalkit judge-default set` replaces the whole default judge, so set the
  options you want again. `PATCH /api/judge-default` is removed; use `PUT`.
- **SDK:** To re-score an experiment that brought its own judge before this
  release, pass the judge it stored, with `reasoning_effort="high"` and
  `max_tokens=32768`, to `evaluate_experiment`; a judge without them is
  refused as a different judge.
- **Packaging:** `evalkit-py[server]` installs Procrastinate 3.12
  (`>=3.12,<3.13`), and `litellm` is a new dependency.
- **Extending evalkit:** A package that builds `JudgeSettings(provider=...,
  model=...)` itself now gets no effort and no max tokens; set them if it
  relied on the old defaults. `get_allow_private_endpoints` now takes the
  signed-in user.

### Features

- **Tracing:** The server stores the app runs of every agent whose
  trajectories come from traces. Every 5 minutes it stores each settled
  session that is not an eval run, with its trajectory as ATIF and its gauge
  readings, and stores it again when more spans arrive. The run page shows
  the readings, and `GET /api/agents/{agent}/runs/{run_id}/evaluations`
  returns them. For an agent with a trace source, the server first imports
  its new traces from Phoenix or Langfuse; these imports show on the Import
  tab as "by schedule".
- **Server:** The server stores the app runs of every shared agent whose
  harness serves its own trajectories. It lists the harness's new runs
  (`GET /runs`), reads each one's status and stores those with a final
  status, one per harness session. Runs still running are read again for up
  to 24 hours.
- **Server:** Each agent has its own schedule for storing app runs: "App runs
  schedule" (cron, UTC, `*/5 * * * *` by default), "Store app runs since"
  (one day ago by default) and, for a shared harness agent, "Runs per pass"
  (100 by default, 1,000 at most). They are on the agent form,
  `evalkit agents create` / `edit` (`--app-runs-cron`, `--app-runs-since`,
  `--app-runs-per-pass`) and the agents API. Setting "Store app runs since"
  earlier makes the next pass go back to it, for example to fill in
  trajectories after fixing a mapping.
- **Server:** `evalkit worker --config config.yaml` runs the job worker as
  its own process; set `worker.embedded: false` so that `evalkit serve` runs
  none.
- **CLI:** `evalkit db downgrade --config config.yaml --revision <revision>`
  undoes schema migrations down to a revision, dropping the tables and
  columns they added, with their data.
- **Extending evalkit:** A package built on evalkit can add tools to the MCP
  server at `/mcp` (`create_app(mcp_extensions=[McpExtension(...)])`), add
  sections to the trajectory viewer's sidebar on the run page
  (`useRunSidebar`), keep tables of its own in evalkit's database (entry
  point group `evalkit.migrations`), and run jobs on evalkit's job queue
  (`run_worker` with `queues`, `blueprints` and `additional_context`).
- **Extending evalkit:** `create_app` takes `resolve_allow_private_endpoints`,
  a function from a tenant id to whether that tenant may use private
  addresses. Both requests and the job worker use it.

### Improvements

- **Evaluators:** The judge calls its model through LiteLLM, so it works with
  OpenAI, Anthropic, Gemini, OpenRouter, Azure or a LiteLLM proxy, and no
  longer fails with a 400 on OpenAI's gpt-5 and gpt-4.1 models. Each LLM
  provider has an API type (`evalkit llm-providers create … --api-type`,
  default `openai`). `evalkit judge-default set --param key=value` passes
  sampling parameters such as `temperature`, and a judge you bring takes
  `--judge-api-type`. The web UI's LLM provider form has presets and an API
  type, and the default judge form takes effort, max tokens and parameters.
- **Review:** A case removed from a promotion source by a whole-dataset sync,
  or whose promoted version gets changes requested there, is now removed from
  the promotion target too. A case that comes back at an approved version is
  promoted again. `evalkit sync` and `evalkit review request-changes` print
  `removed from <target>: <case ids>`.
- **CLI:** `evalkit sync` of a whole dataset names the cases it removed. A
  sync of one folder names the cases no longer under it and gives the
  whole-dataset command that removes or moves them. A case's source column
  shows its path inside the dataset (`tax/case.yaml`).
- **Sign-in:** When the identity provider doesn't let the CLI use the device
  authorization grant, `evalkit login --no-browser` says so and names the
  machine client variables (`EVALKIT_SERVER_URL`, `EVALKIT_OIDC_CLIENT_ID`,
  `EVALKIT_OIDC_CLIENT_SECRET`) to use instead.
- **Web UI:** A signed-out visitor sees the landing page, docs and public
  pages straight away, without "Checking session…". Checking a stored sign-in
  shows a loader with the evalkit logo, and a failed check shows the error
  with a Retry button.
- **Web UI:** Jumping to a step in a trajectory outlines the whole step and
  keeps its header in view. Agent, evaluator, LLM provider and workspace
  forms show their errors above the Save button.

### Fixes

- **Tracing:** Fixed saving a Phoenix agent with a trace filter, and every
  import for it, timing out on a large Phoenix project (502 `trace source ...
  did not answer`). The filter check now runs over the last hour only, not
  the whole project.
- **Server:** Fixed `POST /api/agents` answering 500 for a URL with no host
  or a port above 65535; such URLs, and schemes other than http and https,
  now answer 400. Starting, resuming or re-scoring an experiment now also
  checks its shared remote evaluators against the private-address rule.
- **Server:** Fixed the replaced attempt of a resumed experiment run showing
  under app runs on the Runs page.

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
