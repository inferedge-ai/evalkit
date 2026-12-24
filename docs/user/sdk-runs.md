# SDK runs

`run_experiment` runs an experiment from your own code: it calls your task once per case and repetition, stores the runs on this server, and scores them with the judge, the remote evaluators of the agent's workspace and any Python evaluators you pass. The agent is a code-driven agent on the server (no harness URL), created once with `evalkit agents create`. Invoking the agent, timeouts and stopping are your code.

```python
# run_evals.py — python run_evals.py
from evalkit.sdk import run_experiment, RunResult, evaluator, tracing
from myagent import MyAgent, setup_tracing

setup_tracing()                          # your own OpenTelemetry provider and instrumentors
tracing.register(agent="myagent-sdk")   # add this server as an export destination
agent = MyAgent()

def task(input: dict, files: list) -> str:
    return agent.ask(input["question"], attachments=[f.path for f in files])

@evaluator(name="citation_check")
def citation_check(case, run) -> float:
    cited = {c["url"] for c in (run.output or {}).get("citations", [])}
    return 1.0 if cited >= set(case.config["required"]) else 0.0

if __name__ == "__main__":
    result = run_experiment(dataset="finance", agent="myagent-sdk", task=task,
                            evaluators=[citation_check], concurrency=4)
```

## The task

`run_experiment` calls the task once per case and repetition; each call is one run, with its own session id. A sync or async callable. Parameters bind **by name** from this set, so their order does not matter; any other required parameter is an error before the first call, and an optional one keeps its default.

| Parameter  | Value                                                                 |
| ---------- | --------------------------------------------------------------------- |
| `input`    | the case input, verbatim, minus `files`                               |
| `messages` | the conversation so far, as `{"role", "content"}` dicts (see [Conversations](#conversations)); on any other case, `[{"role": "user", "content": <input.question>}]`, or `[]` when the input has no `question` string |
| `files`    | `list[Fixture]`, the case's fixture files, downloaded before the call |
| `model`    | the `model` argument of `run_experiment`, or `None`                   |
| `metadata` | a dict with the keys below                                            |

A `Fixture` has:

- `name`: the fixture key the case names.
- `path`: where the file sits on this machine.
- `context`: the file's description from the fixture registry, or `None`. A Harness API agent gets the same text with each file; show it to your agent the same way (for example an "Attached files" block ahead of the question).

`metadata` holds:

- `session_id`: the SDK's session id for this run, the `session.id` of its `evalkit.run` span.
- `experiment_id`: the experiment, or `None` on a dry run.
- `case_id`: the case.
- `repetition`: 1 for the first repetition, 2 for the second, and so on.
- `tags`: the case's tags.
- `turn`: on a conversation case only, which user message this call answers: 1 for `input.question`, 2 for the next, and so on.

`model` is the only way `run_experiment(model=...)` reaches your agent. The experiment records the requested model either way, so a task without a `model` parameter would silently run the agent's default; `run_experiment` prints a warning before the first call when that happens.

A task with exactly one parameter whose name is not in the table (`def task(q)`) receives the input. `def task(messages)` receives the messages, not the input. Return a `str` (the answer), a `dict` (the structured output) or a `RunResult`:

```python
from evalkit.sdk import RunResult

RunResult(answer="…", output={"citations": []}, model="gpt-5",
          session_id="…",          # override the session the SDK polls
          trajectory={...},        # push an ATIF document instead of tracing
          ended=False)             # conversation cases: True ends the conversation
```

A task that raises records the run as `failed` with the exception and the experiment continues.

## Conversations

A case with a `conversation` block (see [Case schema](case-schema.md#conversations)) is one run in one session, over several turns. `run_experiment` plays the user and calls the task once per user message:

- `messages` holds the whole conversation so far, the new user message last. In `scripted` mode the first call gets `[{"role": "user", "content": <input.question>}]`, the second gets that, the task's answer and the next scripted turn, and so on. In `golden` mode the task is called once, with the case's `history` and then `input.question`.
- `input` is the same case input on every call, so the task can read its configuration from it.
- `metadata["session_id"]` is the same on every call: pass it to your agent as its conversation id. Each call has its own `evalkit.run` span, with the shared `session.id` and `evalkit.turn`.
- Each answer becomes the next assistant message. An output with no answer becomes its JSON text.

The conversation ends after the last scripted turn, after `max_turns` user messages, when a call returns `RunResult(ended=True)`, or when a call fails (it raises, or returns no answer and no output): the run is then `failed` with the error of that turn, for example `turn 2: RuntimeError: agent down`.

A task that returns its own `RunResult(session_id=...)` must return the same one on every call; otherwise the run fails. A trajectory pushed on every call must hold only that call's steps: evalkit joins them into one. When only some calls push one, evalkit reads the session's spans instead; if there are none, the run keeps the pushed ones as a `partial` trajectory. If your agent's trajectory holds the whole session each time, declare it with `--provides session_trajectory=true` (see [Capabilities](#capabilities)): the run then keeps the last one pushed, and is `partial` when it holds fewer user messages than completed turns, or no agent step for one of them. A task that pushes none has its trajectory read from the session's spans. When no trajectory can be read, the run stores the user messages and the replies as its trajectory, with status `unavailable`: `trajectory_rubrics` then reports an error, and evaluators that read only the messages still score it. The run's `conversation` field holds the user messages, the number of turns, why it ended (`ended_by`) and each call's `evalkit.run` span id.

A dataset with conversation cases needs a task with a `messages` parameter: without one, `run_experiment` raises `TypeError` before it creates the experiment.

## An agent in another process

The SDK stamps `session.id` and the `evalkit.*` attributes only on spans made in this Python process. An agent behind HTTP or a job queue, or written in another language, joins the run in one of two ways. Pick one, not both.

- **Continue the trace.** Inject the W3C trace context into the request and have the agent start its spans from it. Every span in a trace belongs to the session of the trace's root, the SDK's `evalkit.run` span, even if the agent stamps its own `session.id` or `gen_ai.conversation.id`.

  ```python
  from opentelemetry import propagate

  def task(input: dict) -> str:
      headers: dict[str, str] = {}
      propagate.inject(headers)            # adds traceparent
      return httpx2.post(AGENT_URL, json=input, headers=headers).json()["answer"]
  ```

- **Return the agent's session.** The agent puts its own session id on its root span as `session.id`, and the task returns it. Use this when the trace context cannot reach the agent, for example through a queue. The SDK moves its `evalkit.run` span into that session, so no empty session is left behind, and the trajectory is built from the agent's trace. On a conversation case, call `tracing.register` in the task's process too: each `evalkit.run` span tells the server when a turn ended, and without them the last turn's spans can be missed when they arrive late.

  ```python
  def task(input: dict) -> RunResult:
      job = agent_api.start(input["question"])           # your API returns the session it opened
      return RunResult(answer=job.wait(), session_id=job.session_id)
  ```

  If your API cannot tell you the session id, send it one instead: pass `metadata["session_id"]` along with the job and have the agent use it as its session id (or wrap the job in `tracing.eval_run(metadata)`, see [Tracing](tracing.md)). Its spans then join the SDK's session and the task returns only the answer.

  ```python
  def task(input: dict, metadata: dict) -> str:
      return queue.submit(input["question"], session_id=metadata["session_id"]).wait()
  ```

Either way the Runs page links the session to its experiment and case.

The agent's exporter needs a [tracing token](tracing.md#tracing-tokens) of the agent's workspace. Mint one with `evalkit tokens create --workspace <workspace> --name <name>`, and set it on the agent's process as `OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20<token>'`, with `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT={{origin}}/api/otel/v1/traces`. It never expires. A login token is not accepted: it expires, and an exporter that holds it would drop every span with nothing but a line in its own log.

## An agent with its own trace store

An OTel agent whose settings name a trace source (`evalkit agents edit myagent --trace-source phoenix --project myagent`, see [Tracing](tracing.md#experiments-that-read-a-trace-source)) needs no `tracing.register`: each run's session is imported from the store.

```python
from evalkit.sdk import run_experiment
from myagent import MyAgent

agent = MyAgent()            # exports to its own trace store, e.g. Phoenix

def task(input: dict) -> str:   # in-process agent on the global provider: no session id to pass
    return agent.ask(input["question"])

if __name__ == "__main__":
    result = run_experiment(dataset="finance", agent="myagent", task=task)
```

The session id follows one rule, here and with the collector:

- An agent that runs in the task's process, on the process's global tracer provider, and continues the current trace needs nothing: its spans join the SDK's `evalkit.run` span.
- Any other agent takes `metadata["session_id"]` as its session id, or the task returns the agent's own id with `RunResult(session_id=...)`.
- An agent in another process that cannot receive the trace context and whose framework cannot put a session id on its spans cannot be linked to its runs.

`evalkit.run` shows in your store as the root of each eval run's trace. A run whose session holds only that span ends `unavailable` with a `trajectory_note` saying so; a task with no tracer provider that neither takes `metadata` nor returns a session id fails at once.

## Datasets and workspaces

- `dataset="finance"` runs your own workspace's copy; if `finance` is a directory under `cases` it is synced first.
- `dataset="finance@dev"` or `dataset="finance", workspace="dev"` runs the shared cases, every review state included.
- `run_experiment` prints the scorecard, then `link: <server>/experiments/<id>`, the experiment's page in the web UI. The result carries the same URL as `result.url`. `evaluate_experiment` ends with the same `link:` line. A dry run creates no experiment, so it prints no experiment link and `result.url` is `None`.
- Each run in `result.runs` has a `url`: the experiment's page for its case. A dry run prints `  link: <url>` under each case whose session the server collected, the agent run's page on the Runs page, and puts it in that run's `url`. A case whose task returned its trajectory, or that has no session id, has no page: no link, and `url` is `None`.
- `case_ids=[...]`, `tags=[...]`, `repetitions`, `model` and `resume=<experiment id>` mean what the same options mean on `evalkit run`.
- `dry_run=True` runs one case (`dry_run=N` runs N) without creating an experiment and prints the answer and what the server made of the session. If the server cannot read a session, that case prints a `trajectory read failed` line and the dry run goes on. Use it while wiring up tracing; the session shows on the Runs page with its case question and case id.

## Notebooks

`run_experiment` refuses to run inside a running event loop. In a notebook use the async form:

```python
from evalkit.sdk import arun_experiment

result = await arun_experiment(dataset="finance", agent="myagent-sdk", task=task)
```

## The agent and the judge

`agent="myagent-sdk"` names an agent on the server; a bare name means your own workspace. Create it once:

```bash
evalkit agents create myagent-sdk --trajectory-source otel --mapping openinference \
  --max-concurrent-runs 4 --provides thinking=true
```

Its `answer` rule and `exclude_spans` live in its span mapping. `evalkit.yaml` still holds the cases and fixtures directories and the credentials; it is optional when your cases are in `evalkit/cases/<dataset>/` and you need no keys.

The judge is the server's default unless you pass one. An admin sets the default with `evalkit judge-default set`. With the default, or any other judge served by an LLM provider configured on the server (`Judge(provider=...)`), the evaluators that use a judge (`answer_rubrics`, `presentation_judge`, `trajectory_rubrics`) run on the evalkit server with its stored key; your machine needs no judge key:

```python
from evalkit.sdk import Judge, run_experiment

run_experiment(dataset="finance", agent="myagent-sdk", task=task)  # the server's default judge
run_experiment(dataset="finance", agent="myagent-sdk", task=task,
               judge=Judge(provider="openai", model="gpt-5"))       # another provider on the server
```

To bring your own judge, pass its base URL and key. Those evaluators then run on your machine. evalkit sends the key only to your judge's base URL; it never stores it on the evalkit server or prints it:

```python
run_experiment(dataset="finance", agent="myagent-sdk", task=task,
               judge=Judge(base_url="https://litellm.example.com", model="gpt-5",
                           api_key=os.environ["LITELLM_API_KEY"]))
```

Re-scoring such an experiment needs the key again: pass the same judge, key included, to `evaluate_experiment(experiment_id=..., judge=Judge(...))`. A different judge (another endpoint or model, or other settings) is refused.

A judge sets `provider` or `base_url`, never both. `tool_trajectory_match`, `required_tools_called` and `max_response_time` always run on your machine. The run page shows `server` or `local` beside each score.

## Capabilities

A code-driven agent has no `GET /capabilities`, so evalkit writes its capabilities onto each experiment itself: `trajectory`, `tool_calls`, `token_usage` and `run_listing` are true; `thinking`, `artifacts` and `workspace` are false. Evaluators gated on a capability skip when it is false. evalkit does not read capabilities from the spans. Set `provides` on the agent (`evalkit agents create --provides`, or `evalkit agents edit`) to declare what it really does, for example `thinking: true` when its spans carry the model's reasoning, or `--provides user_input_tools=ask_person` for a tool through which the agent asks the user (see [Conversations](harness-api.md#conversations)). Declare only what works: a false `true` produces failing scores blamed on the agent.

The agent's input schema is the default (a required string `question`) unless you set one with `evalkit agents create --input-schema` or `evalkit agents edit --input-schema`. Every case input must pass it, in a dry run too; see [Input schema](case-schema.md#input-schema).

## Python evaluators

`@evaluator(name=..., kind="evaluator" | "gauge", requires_trajectory=False)` turns a function into an evaluator. It receives the same `EvalCase` and `EvalRun` the HTTP Custom Evaluator API sends: the case id, input, expected block and this evaluator's config from the case YAML; the answer, structured output and the ATIF trajectory as a dict. Return a float, a `ScoreItem` (`from evalkit.sdk import ScoreItem`), or a list of them. [Case schema](case-schema.md#python-evaluators) lists the fields of `EvalCase` and `EvalRun`. A case selects it by name under `evaluators.custom`, exactly like an HTTP evaluator.

## Bring your own benchmark

A published benchmark is a suite plus a Python evaluator:

1. Write a script that turns the benchmark's file into case YAML. Each case gets the question as `input`. Its grading data (rubrics, reference answer) goes under `evaluators.custom.<grader name>`.
2. `evalkit sync <dir>` puts it in a dataset like any suite.
3. Write the grader as an `@evaluator` with that name. It reads the grading data from `case.config`, and calls its own judge models if it needs any. Pass it to `run_experiment`.

`evalkit lint` and `evalkit sync` warn with `W-CUSTOM-UNKNOWN` for the grader name, because the server can't see a Python evaluator. That warning is expected.

## Re-scoring

Python evaluators live in your script, so a re-score that needs them starts from the script:

```python
from evalkit.sdk import evaluate_experiment

evaluate_experiment(experiment_id="…", evaluators=[citation_check],
                    refetch_trajectories=True)
```

`refetch_trajectories` polls the collector again for runs whose trajectory was `partial` or `unavailable` and re-scores them. `evalkit evaluate` refuses experiments that used Python evaluators and points here.

Next: [Tracing](tracing.md).
