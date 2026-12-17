# 08. SDK run with OTel traces

A developer runs a code-driven agent (no Harness API) from their own Python script with `evalkit.sdk.run_experiment`. The agent's OTel spans go to the evalkit collector, which turns them into trajectories.

## Actors

- **Developer**: creates the agent once (`evalkit agents create research-agent --trajectory-source otel --mapping mapping.json`, no `--harness-url`), then writes the script: a task function, optional `@evaluator` functions, `tracing.register(...)`, `run_experiment(...)`.
- **Script (SDK)**: the developer's Python process. It calls the task once per case and repetition, scores, and writes results through the evalkit API. It reads `evalkit.yaml` for `cases`, `fixtures` and the `credentials` map (keys come from the environment). Without the file, `cases` is `evalkit/cases` and `fixtures` is `evalkit/fixtures` under the current dir, and there are no credentials.
- **Agent code**: whatever the task calls; it emits OTel spans (e.g. via an OpenInference or `gen_ai` instrumentor).
- **evalkit server**: holds the agent, its mapping, the dataset and the experiment. Its collector (`/api/otel/v1/traces`) receives spans; the server serves each session as an ATIF trajectory, built with the agent's mapping.
- **Judge / custom evaluator**: the judge from `judge=Judge(...)`, or the server's default judge (set by an admin). Remote evaluators come from the agent's workspace.
  - A judge served by an LLM provider configured on the server (the default, or `Judge(provider=...)`) is called by the server with its stored key. For each run, the script asks the server to score each judge-using built-in (`POST /api/experiment-runs/<id>/server-evaluations/<name>`) and gets back score rows and judge token usage.
  - A judge you bring (`Judge(base_url=..., api_key=...)`) is called by the script. The key is never stored; `evaluate_experiment` takes the same judge again, key included, and refuses a different one.

## Sequence

### Set up tracing and start

```mermaid
sequenceDiagram
  actor Dev as Developer
  participant SDK as Script (SDK)
  participant S as evalkit server

  Dev->>SDK: tracing.register("research-agent")
  SDK->>SDK: add an exporter to the tracer provider → #lt;server#gt;/api/otel/v1/traces,<br/>headers X-Evalkit-Agent: research-agent + Bearer tracing token (EVALKIT_OTEL_TOKEN, or OTEL_EXPORTER_OTLP_TRACES_HEADERS with OTEL_EXPORTER_OTLP_TRACES_ENDPOINT, required; a login token is not accepted)
  Dev->>SDK: run_experiment(dataset="finance", agent="research-agent", task=fn, evaluators=[...])
  SDK->>SDK: load evalkit.yaml
  SDK->>S: version check, whoami
  SDK->>S: GET agent research-agent@#lt;me#gt;, refuse if it has a harness_url
  SDK->>S: check Python evaluator names against the workspace's remote evaluators
  opt dataset is in my workspace and its directory is in the cases dir
    SDK->>S: sync cases into finance@#lt;me#gt;
  end
  SDK->>S: POST experiment (agent, capabilities from the definition, judge, Python evaluator names, trajectory wait, lease holder)
  S-->>SDK: experiment id
```

### One case

```mermaid
sequenceDiagram
  participant SDK as Script (SDK)
  participant T as Task / agent code
  participant S as evalkit server

  SDK->>SDK: open root span "evalkit run", stamp session.id, evalkit.case_id, repetition, experiment_id
  SDK->>T: task(input, files, model, metadata)
  T-->>S: OTel spans (stamped with the same ids) → collector
  T-->>SDK: str | dict | RunResult(answer, output, session_id?, trajectory?)
  SDK->>SDK: flush spans
  alt task returned a trajectory (pushed)
    SDK->>SDK: validate ATIF
  else
    SDK->>S: poll the session until it settles (≤ trajectory_wait_seconds)
    S-->>SDK: ATIF trajectory: valid | partial | unavailable
  end
  SDK->>S: store trajectory, record run
  SDK-->>SDK: "run #lt;case#gt; ##lt;rep#gt; #lt;status#gt; (trajectory #lt;status#gt;)"
```

### Score, dry run, re-score

```mermaid
sequenceDiagram
  actor Dev as Developer
  participant SDK as Script (SDK)
  participant S as evalkit server

  SDK->>S: status → evaluating
  SDK->>SDK: built-in, remote and Python (@evaluator) evaluators per run
  SDK->>S: publish scores, status → completed
  SDK-->>Dev: ExperimentResult(experiment_id, url, runs)

  Dev->>SDK: run_experiment(..., dry_run=3)
  SDK->>S: read first 3 selected cases (no experiment created)
  SDK->>SDK: call task, wait for each session
  SDK-->>Dev: per case: status, answer, span counts by kind, mapping version, unmapped attributes, trajectory status

  Dev->>SDK: evaluate_experiment(experiment_id=..., evaluators=[...], refetch_trajectories=?)
  SDK->>S: fetch experiment, refuse evaluators not declared at run time
  SDK->>SDK: score, retry errored, keep successful
  SDK->>S: publish scores, status → completed
```

## Expected outcomes

- Spans exported during a run carry `session.id`, `evalkit.case_id`, `evalkit.repetition` and `evalkit.experiment_id`; each run is one session.
- The experiment appears in the UI under the dataset; each run shows its trajectory built from spans.
- A code-driven agent is always personal, so the experiment lives in the personal workspace of the user who starts it.
- The task may return a `str` (answer), a `dict` (structured output) or a `RunResult`; a `RunResult` may carry its own `session_id` or a pushed ATIF trajectory.
- `split=` and `case_ids=` narrow the selection; `repetitions`, `concurrency` and `model` behave like the CLI.
- `model=` with a task that has no `model` parameter prints a warning; the model is still recorded.
- `dry_run=N` creates no experiment and writes no runs; it prints a per-case report for wiring checks.
- The status moves `running` → `evaluating` → `completed`, or `failed`. The script holds a lease while it works; a script that dies leaves the experiment `failed` once the lease expires.
- `resume=<id>` skips completed (case, repetition) pairs. The latest attempt per (case, repetition) replaces the failed one in the scorecard.
- `evaluate_experiment` re-scores, including Python evaluators passed again by the script.
- The CLI's `evalkit evaluate` refuses experiments that used Python evaluators.
- `ExperimentResult.url` points at `/experiments/<id>`.
- Runs show in the agent's Runs browser as sessions (`/runs?agent=research-agent@<me>`).

## Error cases

- A dataset in your workspace with no directory under the cases dir (`evalkit/cases/<dataset>/` without `evalkit.yaml`) and no copy on the server: `unknown dataset: <ref>`. When the server holds a copy, the run prints `no directory <path>; running <dataset> as the server holds it, without syncing` and runs that copy.
- Unknown agent: `unknown agent: <ref> — create it with evalkit agents create`.
- Agent has a `harness_url`: `<agent> has a harness_url, so evalkit drives it through its Harness API: run it with evalkit run <dataset> --agent <agent>`.
- Python evaluator name that clashes with a remote evaluator: `python evaluator(s) <names> are also remote evaluators in @<workspace>`.
- Called inside a running event loop: `RuntimeError`, use `arun_experiment` / `aevaluate_experiment`.
- No tracer provider and the task returned no `session_id`: run error `no tracer provider configured and the task returned no session_id`.
- Two runs return the same `session_id`: the second fails with `session id <id> was already used in experiment <exp>; each run needs its own session id`.
- Task returns another type: run error `task protocol violation: …`.
- Task raises: the run is recorded as failed with the exception text; other runs continue.
- No spans settle in time: `trajectory_status` `unavailable` (or `partial`); scoring goes on without a trajectory.
- Spans for an unknown agent: the collector answers 404 `unknown agent: <ref> — create it with evalkit agents create`.
- A second resume or evaluate on an experiment whose lease is live: 409.
- Scoring fails: the exception carries `experiment <id> is not fully scored; finish it with evalkit.sdk.evaluate_experiment(experiment_id=<id>, evaluators=[...]) passing <names>`. With no Python evaluators it ends ``evalkit.sdk.evaluate_experiment(experiment_id=<id>) or `evalkit evaluate <id>` ``.
- `evaluate_experiment` with an evaluator not declared at run time: `python evaluators <names> were not part of experiment <id> (declared: …)`.
