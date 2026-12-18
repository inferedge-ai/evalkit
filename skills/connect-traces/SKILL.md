---
name: connect-traces
description: Use when wiring a client's OpenTelemetry traces into evalkit so run_experiment or a harness run gets trajectories, when creating an OTel agent (it needs a span mapping), or when `evalkit traces check` shows wrong span kinds, empty messages or missing tokens.
---

# connect-traces

## Overview

evalkit scores an agent on its **trajectory**: the LLM calls, messages, tool
calls and token counts of one run. When the agent emits OpenTelemetry spans,
evalkit builds that trajectory from the spans itself: the agent exports every
span to the evalkit server (the **collector**), the server groups the spans of
one run into an **agent session** by the `session.id` attribute, reads each
span into the evalkit span format (**ESF**) with a **mapping**, and converts
the session to ATIF. Nothing in the client's code converts anything.

Your job ends when `evalkit traces check` shows the right span kinds,
messages, tool calls and tokens for one session. Scoring, scorecards and the
ATIF conversion are evalkit's side and need nothing from you.

Traces replace the trajectory only. The files a run wrote (the run's
Workspace tab in evalkit) come from the Harness API files endpoints, which
spans do not carry. If the developer wants that tab, the agent needs a
Harness API with those endpoints (see the evalkit-usage skill).

Every OTel agent has its own mapping, set when the agent is created.
evalkit ships mapping **presets**: `evalkit traces mapping presets` lists them
and `--mapping <preset>` uses one by name. There is one per popular framework:
`langchain`, `crewai`, `agno`, `llamaindex`, `google-adk`,
`claude-agent-sdk` and `mastra`. Pick the agent's framework first;
[Framework mappings](../evalkit-docs/framework-mappings.md) lists which preset
fits which framework (LangGraph, OpenAI Agents SDK and Pydantic AI use the
generic presets as they are) and the agent-side changes each one still needs.
(`evalkit-docs/` sits beside the installed skills; in the evalkit
repository the page is `docs/user/framework-mappings.md`.)
Otherwise fall back to the two generic presets: `openinference` for spans
with `openinference.span.kind`, and `gen_ai` for spans with
`gen_ai.operation.name`. Use the preset by name when it fits. When the
agent's attributes differ, print the preset to a file, edit the file and push
it as a draft (step 6). The mapping also holds
two run-level settings:

- `answer`: where the run's answer comes from. `root` (the usual value), a
  span name, or `<span name>.<output key>`.
- `exclude_spans`: spans left out of the trajectory, by name glob
  (`"OpenAILike.*"`), attribute (`{"attribute": K, "equals": V}`) or
  instrumentation scope (`{"scope": "mcp"}`).
- `rekind_spans`, `main_agent`, `subagent_spans`: change a span's kind, pin the
  main agent, or keep sibling agents apart. See
  `references/span-mapping-schema.md`.

A span the agent's mapping cannot read is not an error: it comes out as kind
`other` with every attribute listed as unmapped, and the trajectory simply
lacks it. That is what a wrong mapping looks like in the check.

## Steps

1. **Identify the instrumentation.** Grep the repository for `openinference`
   and `gen_ai.`. Note which one applies, or neither. Then make sure the
   instrumentation records message content: without it evalkit gets token
   counts but no messages, tool arguments or results, and the trajectory is
   close to empty. The GenAI conventions turn content capture off by
   default; the usual switches are:

   | Instrumentation | Switch |
   | -- | -- |
   | OpenTelemetry GenAI instrumentations (Python `opentelemetry-instrumentation-openai-v2`, Google GenAI, Vertex AI, …) | `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true` |
   | OpenInference | on by default; check `OPENINFERENCE_HIDE_INPUTS` / `OPENINFERENCE_HIDE_OUTPUTS` (and the `_MESSAGES` variants) are not `true` |
   | OpenLLMetry (Traceloop) | on by default; check `TRACELOOP_TRACE_CONTENT` is not `false` |
   | Vercel AI SDK | `experimental_telemetry: { isEnabled: true }`; `recordInputs` / `recordOutputs` default to on |

   Turn it on wherever spans are exported to evalkit: the process that runs
   the eval, and any deployed agent or worker those runs call. Whether a
   deployed agent also exports its app traffic (runs outside any experiment:
   production, staging, or by hand) is the developer's choice; ask them.
   evalkit shows app sessions on the Runs page too, and `evalkit runs pull
   <agent> --source app` downloads them. Exporting app traffic is also what
   lets the eval-driven-development skill mine new cases from real runs
   (its Loop 2).
   To export only eval runs, see "Choosing what a shared worker exports"
   below.
2. **Create the agent with a mapping.** Pass the framework's preset (or the
   generic one from step 1) by name. `--mapping` also takes the path of a
   mapping JSON file; use that when the repo already holds one for this
   agent. A value that names an existing file is read as the file, even when
   a preset has the same name. Add `--harness-url`
   when the agent also has a Harness API; leave it out for a code-driven
   agent.

   ```bash
   evalkit traces mapping presets
   evalkit agents create <agent> --trajectory-source otel --mapping openinference
   ```

   A named agent must exist before any span arrives: the collector refuses
   spans for an unknown agent, and neither a token nor the first export
   creates one. Spans that name no agent are the exception: their LLM,
   agent and RAG spans, when the trace holds an LLM span, go to an auto agent
   `<service.name>:<root span name>` the collector creates in the token's workspace
   (fine for a plain LLM call, see
   [Single LLM calls](../evalkit-docs/tracing.md#single-llm-calls)). Other
   unnamed spans are refused through OTLP partial success (`rejected_spans`
   in the response). The Python exporter ignores partial success, so the
   app logs nothing; only the server logs `otel spans refused`.
3. **Register the exporter.** Every exporter needs a tracing token of the
   agent's workspace. Ask the developer to mint one (a writer of the
   workspace; the default is their personal workspace), or to open
   Settings › Workspace › Tracing tokens in the UI:

   ```bash
   evalkit tokens create --workspace <workspace> --name "<where it runs>"
   ```

   It prints the token once, with the two variables to set on every process
   that exports:
   `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=<server>/api/otel/v1/traces` and
   `OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20<token>'`. Keep the
   `%20`: header variables are URL-encoded and Python OpenTelemetry drops a
   header with a raw space. Keep the token out of files the repo tracks. One token covers
   every agent of the workspace, so a process that runs several agents needs
   one. A login token is not accepted: it expires and a long-running worker
   then loses every span without an error of its own.

   *After* the client's own tracer provider is set up, add

   ```python
   from evalkit.sdk import tracing

   tracing.register(agent="<agent name>")
   ```

   When one process runs several agents, call `tracing.register()` with no
   agent and wrap each agent's work in `with tracing.agent("<agent>"):`. The
   block sets `evalkit.agent` on every span started inside it; blocks nest,
   the inner one wins, and it beats the agent `register` names. A span
   started outside any block takes its parent span's agent; one that still
   names no agent is exported as it is: it lands under an auto agent when
   its trace holds an LLM span, and is refused otherwise.

   `register` adds an exporter to the provider that exists; placed before the
   client's setup it creates a second provider and the agent's spans never
   reach it.
   When the client builds its own pipeline and should not touch the global
   provider, use the parts `register` is made of:
   `tracing.processor(agent=...)` returns evalkit's batch processor (it also
   stamps the run's `session.id` and `evalkit.*` attributes),
   `tracing.exporter(agent=...)` the OTLP HTTP exporter inside it, and
   `tracing.headers(agent=...)` its headers. `agent` is optional in each,
   but only the processor reads `tracing.agent` blocks: an exporter or
   headers used alone send spans as they are. All three read the endpoint
   and token like `register` does: `EVALKIT_OTEL_TOKEN` with
   `EVALKIT_SERVER_URL` (or the logged-in server), or else the OTel trace
   variables above, both of them.
   `register` only sees spans that pass through the provider's span
   processors. Code that hands spans straight to one processor or exporter
   (a bridge that converts another tool's spans, for example) bypasses it;
   give that code `tracing.processor(...)` as well, or one
   `SynchronousMultiSpanProcessor` that holds every processor, evalkit's
   included. Such spans are already finished, so the processor cannot stamp
   them: the bridge copies `session.id` onto each span it converts.
   A non-Python agent, or any exporter outside the process that calls
   `run_experiment`, uses its own OpenTelemetry SDK with the same two
   variables and names the agent with the `evalkit.agent` span or resource
   attribute (`OTEL_RESOURCE_ATTRIBUTES=evalkit.agent=<agent>`), or with
   `X-Evalkit-Agent=<agent>` added to `OTEL_EXPORTER_OTLP_TRACES_HEADERS`. The
   collector reads the span attribute first, then the resource attribute,
   then the header. A bare name is an agent in the token's workspace; a span
   that names no agent lands under an auto agent when its trace holds an
   LLM span, and is refused through OTLP partial success otherwise.
   LLM spans that carry the full input of every call (OpenInference and
   GenAI instrumentations do) are large, so also set
   `OTEL_BSP_MAX_EXPORT_BATCH_SIZE=16` and `OTEL_EXPORTER_OTLP_TIMEOUT=60`
   on every process that exports (seconds in Python; other SDKs read
   milliseconds, `60000`). The server refuses a batch over
   `otel.max_batch_bytes` (16 MiB by default) with `413` and the spans are
   lost, and the default 10 s timeout is too short for multi-MB spans.
4. **Run one session.** `run_experiment(..., dry_run=True)` runs one case,
   creates no experiment, and prints the session id (`session <id>: N spans
   ...`). The agent's own entry point works too; the Runs page lists the
   session either way.
5. **Check it.**

   ```bash
   evalkit traces check <agent> <session id> --dump spans.json
   ```

   Read the lines against this table. `spans.json` holds the raw attributes.

   | Line | What it tells you |
   | -- | -- |
   | `session` | span count, trace count, settled or not |
   | `root` | the root span's name and kind; missing root means the session id is not on the root span |
   | `mapping` | the active version, `vN` |
   | `llm` | spans read as `llm`, the model, token totals; `no llm spans` means the kind rule does not match; `without messages` means those spans carry no messages, usually because message content capture is off; `attributes dropped by the OTel SDK` means those spans passed the SDK's 128-attribute limit and lost messages or parts of them, so set `OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT=4096` in the agent's environment |
   | `tools` | spans read as `tool`, and how many carry a `tool_call_id` that matches a call the LLM spans emitted; a gap means tool spans exist but their call ids are not read, so results only match by time and order; `in no step` names tool spans that started before any LLM span and so are not in the trajectory |
   | `unmapped` | attributes no rule read, apart from the mapping's `known_attributes` |
   | `trajectory` | ATIF steps, tool calls, subagents |
   | `steps` | shown only when there are more LLM spans than LLM steps; check `exclude_spans` and the kind rule |
   | `subagents` | shown only when subagents hold every LLM call and the main agent none; usually an outer wrapper span; set `main_agent` or `exclude_spans` |
   | `answer` | shown only when the mapping's `answer` rule names a span the session does not have; fix the name (a copied placeholder such as `<agent name>`, or a typo) |

   Each line of the check output starts with `✓` (fine), `!` (a warning) or
   `✗` (a failure). Read every `!` line, even when the check exits 0: each
   one names a trajectory that is likely wrong, such as tool spans with no
   tool calls in the trajectory, or subagents holding all the LLM calls while
   the main agent has none.

   An AGENT span (`openinference.span.kind=AGENT` or
   `gen_ai.operation.name=invoke_agent`) becomes a subagent named by its
   `agent.name` (`gen_ai.agent.name`) only when it sits under a tool span or
   carries the `tool_call_id` that started it. Every other AGENT span (an
   outer wrapper, graph nodes tagged AGENT, one root span per chat turn) is
   merged into the main agent. When that is wrong for the agent, set
   `main_agent` or `subagent_spans` in the mapping; drop duplicate spans with
   `exclude_spans` and fix a wrong kind with `rekind_spans`.

   If the check fails with `413` and names `otel.max_session_bytes`, the
   session holds more span attributes than the server will build into a
   trajectory (384 MiB by default). The limit counts what a build loads: the
   input messages of the first LLM call under each root span and in each subagent, and the output, tool calls
   and tokens of every LLM call, not the input of later calls. Check a shorter session, and tell the
   developer: the deployment's admin can raise the limit together with the
   server's memory.

   When the lines look right, stop.
6. **Fix the mapping** when they do not. Print the preset the agent was
   created with into a file in the repo (skip this when the repo already
   holds the agent's mapping file), then edit `evalkit/span-mapping.json` (it is
   JSON, one rule per ESF field) and change the attribute keys to the ones in
   `spans.json`.
   `references/span-mapping-schema.md` explains every rule shape and the
   three message formats. Push it as a draft and check with it:

   ```bash
   evalkit traces mapping presets openinference > evalkit/span-mapping.json
   evalkit traces mapping push <agent> evalkit/span-mapping.json
   evalkit traces check <agent> <session id> --mapping draft
   ```

   Repeat until the unmapped list holds nothing that matters and the counts
   are right. A push replaces the previous draft and gets the next version;
   pushing the same document again keeps the draft's version.
7. **Activation needs the developer's approval.** If the developer has
   approved the document in this conversation, run
   `evalkit traces mapping activate <agent> <version>` with the version
   `mapping push` printed for the draft you checked.
   Otherwise tell them to review it on the agent's Mappings tab (Agents →
   the agent → Mappings in the web UI) and activate it there. Green check
   output is not approval; a mapping applies to every future run of the agent.

## An agent that keeps its own trace store

When the agent already sends its spans to a registered trace source and the
developer would rather not add the exporter, skip step 3: name the store on
the agent instead. evalkit imports traces from trace sources. Supported
today: Phoenix and Langfuse. For another, the developer files a GitHub issue
at https://github.com/inferedge-ai/evalkit/issues.

```bash
evalkit agents edit <agent> --trace-source <source> --project <project>
```

When the project holds other agents' traces too, add `--trace-filter` with
the store's own query: a Langfuse
[filter JSON array](https://langfuse.com/docs/api-and-data-platform/features/observations-api#observations-filters),
or a Phoenix
[trace filter expression](https://arize.com/docs/phoenix/tracing/how-to-tracing/filter-expressions#trace-filters)
such as `metadata['agent'] == 'stock-agent'` (see "Picking the agent's traces" in
[`tracing.md`](../evalkit-docs/tracing.md#picking-the-agents-traces-the-trace-filter)).

For Langfuse (see [`tracing.md`](../evalkit-docs/tracing.md#langfuse)):

- Use the `langfuse` preset whatever the agent sends Langfuse; a `gen_ai` or
  `openinference` mapping finds no messages on spans read from Langfuse.
- An `@observe` agent logs function arguments, not messages: point
  `input_messages` at them with `path` (for example `args.0` with
  `message_format: openai`), then check one session.
- An OTel exporter must send the header `x-langfuse-ingestion-version: 4`
  to Langfuse, or spans can take up to 15 minutes to show and experiments
  miss them. Check the agent's exporter and add it.

Experiments then import each run's session from the store (see "Experiments
that read a trace source" in
[`tracing.md`](../evalkit-docs/tracing.md#experiments-that-read-a-trace-source)).
An agent that runs in the task's process and continues the current trace
needs no task change. Any other agent takes `metadata["session_id"]` as its
session id, or the task returns its own id with `RunResult(session_id=...)`.
Check with `run_experiment(..., dry_run=True)`, then read the run's
`trajectory_note` when a trajectory is missing:

- `only evalkit's run span was found`: the agent's spans went to another
  trace or tracer provider. Pass `metadata["session_id"]` to the agent, or
  return `RunResult(session_id=...)`.
- `session ... not found in project ...`: nothing in the store carries the
  session id. Check the project and that the agent uses the id. For Langfuse,
  check the exporter sends `x-langfuse-ingestion-version: 4`.
- `spans still arriving after N s`: raise `--import-wait`.

## An agent in another process

`tracing.register` stamps `session.id` and the `evalkit.*` attributes only on
spans made in the process that calls `run_experiment`. An agent behind HTTP
or a job queue, or written in another language, joins the run in one of two
ways. Pick one, not both.

- **Continue the trace.** The task injects the W3C trace context into the
  request (`opentelemetry.propagate.inject(headers)`) and the agent starts its
  spans from it (`traceparent`). Every span in a trace belongs to the session
  of the trace's root, the SDK's `evalkit.run` span, even when the agent
  stamps its own `session.id` or `gen_ai.conversation.id`. The task returns
  only the answer.
- **Return the agent's session.** The agent puts its own session id on its
  root span as `session.id`, and the task returns
  `RunResult(answer=..., session_id=<that id>)`. Use this when the trace
  context cannot reach the agent, for example through a queue. The SDK moves
  its `evalkit.run` span into that session so no empty session is left
  behind, and the server builds the trajectory from the agent's trace.

Either way the run's row on the Runs page links the session to its case.

A queue-backed agent usually opens its session in the worker, after the API
call has returned. Two ways to get the session id to evalkit, no new field
needed on either path:

- **Code-driven (`run_experiment`).** The task returns
  `RunResult(session_id=...)` with whatever id the agent's own API returns.
  If the API cannot return one, the task passes `metadata["session_id"]`
  (the SDK's own session id) along with the job, and the agent uses it as
  its session id; the task then returns only the answer.
- **Harness API with an `otel` trajectory source.** The session evalkit polls is the `run_id`
  that `POST /runs` returns. Return the agent's own session id as `run_id`,
  or stamp the returned `run_id` on the job's spans as `session.id`.

## Choosing what a shared worker exports

A worker that serves app and eval runs exports every span it makes, so each
app turn also becomes a session on the evalkit server, where
the developer can browse it on the Runs page. That is a valid setup; ask the
developer whether they want it. evalkit provides the stamping to tell eval
runs apart either way. To export only the eval runs:

```python
from evalkit.sdk import tracing

provider.add_span_processor(tracing.processor(agent="<agent>", only=tracing.is_eval_span))


def handle_job(job):
    if job.evalkit:  # the task's metadata, sent with the job
        with tracing.eval_run(job.evalkit):
            return run_agent(job)
    return run_agent(job)
```

`eval_run` stamps `session.id` (the SDK's session id) and the `evalkit.*`
attributes on every span started inside it, so those spans also join the
run's session. `is_eval_span` is true for a span that carries
`evalkit.case_id`. Spans started in another thread need that thread inside
`eval_run` too. Do not use a sampler: it drops spans for every exporter, the
client's own backend included.

A harness agent learns that a run is an eval run from the `metadata` of
`POST /runs` (`experiment_id`, `case_id`, `repetition`). That is what it
passes to `eval_run`, with the `run_id` it returns as the session id:
`tracing.eval_run({**metadata, "session_id": run_id})`.

`only` decides by trace. It runs on each span as it starts and as it ends;
once it is true for one span, the processor keeps every span of that trace
that reaches it, including finished spans a bridge hands straight to
`processor.on_end` and the job's spans started before `eval_run`. Other
traces are dropped. A custom `only` picks whole traces the same way.

- **Order.** A span is kept when its trace is already marked as the span
  ends. The first span started inside `eval_run` marks the trace as it
  starts, so spans that end before it and spans bridged later are kept. A
  span that ends before any span of its trace was marked is dropped; a
  bridge that may hand spans over that early can copy the `evalkit.*`
  attributes onto them so each marks its own trace.
- **Bridges.** Still copy `session.id` onto every converted span: the server
  takes a trace's session from its root span when the root reaches it, and
  from each span's own `session.id` otherwise.
- **Memory.** The processor remembers the 10,000 most recently used eval
  traces and forgets the oldest.
- **Other processes.** Spans from another process in the same trace (an MCP
  gateway pod, for example) never reach this processor; they go through that
  process's own exporter. That process makes its own choice: continue the
  trace, wrap its work in `eval_run` with the run's metadata sent along with
  the request and filter with `only=tracing.is_eval_span`, or export
  everything. Ask the developer which.

A worker in another language does the same with its own processor: forward
a span to the evalkit exporter only when its trace has a span carrying an
attribute the worker set on eval jobs.

## Capabilities of a code-driven agent

A code-driven agent has no capabilities endpoint, so evalkit records
`thinking: false` (and `artifacts`, `workspace` false) for it and never reads
capabilities from spans. When the agent's spans carry the model's reasoning,
set it on the agent:

```bash
evalkit agents edit <agent> --provides thinking=true
```

Declare only what works; evaluators gated on a flag trust it.

If the agent's spans cannot be expressed with the rule shapes in the schema
reference, open an evalkit issue rather than working around it.

For bugs, feature requests and feedback on evalkit, open an issue at https://github.com/inferedge-ai/evalkit/issues; questions go to https://github.com/inferedge-ai/evalkit/discussions.
