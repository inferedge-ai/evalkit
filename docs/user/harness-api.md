# Harness API

The Harness API is the HTTP contract a client's agent harness implements so evalkit can drive it: start a run, poll its status, serve its trajectory. Agents in a shared workspace are driven by this server; agents in a personal workspace by `evalkit run` from their owner's machine. The OpenAPI schema ships inside the CLI:

```bash
evalkit contracts export --target ./contracts   # harness-api-v1.json, atif-accepted.json, …
```

Each endpoint lets evalkit do one thing. Every Harness API has the first three; declare the rest in the capabilities response when you implement them. An agent on the SDK + traces path has no Harness API and none of these endpoints; evalkit sees what its task returns and the spans it exports.

| Endpoint                                              | Lets evalkit                                                                          | Capability flag           | Without it                                                                                                     |
| ----------------------------------------------------- | ------------------------------------------------------------------------------------- | ------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `GET /capabilities`                                   | see what the harness supports and gate evaluators on it (snapshotted per experiment)  | part of every Harness API | —                                                                                                              |
| `POST /runs`                                          | invoke the agent: start one run in a fresh session with the case input and files      | part of every Harness API | —                                                                                                              |
| `GET /runs/{id}`                                      | wait for the run and read its answer, structured output, model and artifact list      | part of every Harness API | —                                                                                                              |
| `GET /runs/{id}/trajectory`                           | read the trajectory (ATIF): the run view, trajectory evaluators and token/cost gauges | `provides.trajectory`     | trajectory evaluators skip, unless the agent's trajectory source is `otel` and the trajectory comes from spans |
| `GET /runs/{id}/files`, `GET /runs/{id}/files/{path}` | read the workspace: the run's Workspace tab, downloads and artifact copies            | `provides.workspace`      | no Workspace tab; artifacts the run reports are not copied                                                     |
| `GET /runs`                                           | list the agent's sessions on the Runs page and for `evalkit runs list`/`runs pull`, including ones evalkit did not start; `since`/`until` filter by creation time, which a shared agent's harness must apply | `provides.run_listing`    | the Runs page is empty for this agent                                                                          |
| `POST /runs/{id}/answer`                              | answer a question the agent asks in the middle of a run                               | `accepts.user_input`      | the agent is never asked to pause, and a run that pauses fails                                                 |
| `POST /runs/{id}/stop`                                | cancel a run that hit its time limit                                                  | `accepts.stop`            | timed-out runs keep running on the harness                                                                     |
| `POST /runs/{id}/cleanup`                             | remove what the run's session created, once the run is stored                         | `accepts.cleanup`         | what an eval run creates stays in the harness's systems, and later runs can find it                            |

`POST /runs` takes JSON, or multipart when the case has fixture files and the harness accepts `files` but not `file_urls`. Run status moves through `queued`, `running`, then one of `completed`, `failed`, `cancelled`. An agent that can [ask questions during a run](#questions-during-a-run) also reports `awaiting_input`.

A code-driven agent (no `harness_url`) has none of these endpoints, so its runs have no Workspace tab. To see an agent's files in evalkit, give it a Harness API with at least the files endpoints; its trajectory can still come from traces.

Every request carries `x-api-key`. Two rules matter more than the rest:

- **Capabilities honesty.** Declare only what works. evalkit neutral-skips evaluators whose inputs the harness does not provide; a false `true` produces failing scores blamed on the agent.
- **Implement stop.** evalkit calls stop on timeout when `accepts.stop` is true; a harness without it leaks resources on every timed-out run.

## Input schema

Every case input must pass the agent's input schema; `evalkit run` and `evalkit lint --agent` refuse inputs that fail it. A harness declares its schema as `input_schema` in `GET /capabilities`:

```json
{
  "agent": "support-bot",
  "input_schema": {
    "type": "object",
    "required": ["turns"],
    "properties": {"turns": {"type": "array", "items": {"type": "string"}}}
  },
  "check_input": {"turns": ["Hi. Reply with one word."]}
}
```

Without `input_schema`, the default applies: an object with a required string `question`. Declare `check_input` too when the default probe `{"question": "Hi. Reply with one word."}` does not pass your schema, so `evalkit harness check` can run. See [Input schema](case-schema.md#input-schema).

## Conversations

A harness that can hold a conversation over several user turns declares `accepts.conversation: true` and `provides.trajectory: true`: evalkit reads the agent's replies from the trajectory. evalkit then sends each user turn as its own `POST /runs`, with the same case `input` every turn and a `conversation` that holds the dialogue so far:

```json
{
  "input": {"question": "Book a table for two."},
  "metadata": {"case_id": "booking", "turn": 2},
  "conversation": {
    "session_id": "s-81f2",
    "messages": [
      {"role": "user", "content": "Book a table for two."},
      {"role": "assistant", "content": "Which evening?"},
      {"role": "user", "content": "Friday at eight."}
    ]
  }
}
```

- The first turn has no `session_id`. The harness starts a session and answers `{"run_id": "...", "session_id": "..."}`; evalkit sends that `session_id` on every later turn of the conversation.
- Every turn gets a new `run_id`, which works with the other `/runs/{id}` endpoints as any run's does. A turn that reuses an earlier run id fails the check.
- `messages` is the whole dialogue, oldest first, and always ends with the user turn to answer. A harness that keeps its own session history reads only the last message and answers from its own history; one that keeps none replays them all.
- A harness that keeps its own history also ignores `input` and `files` on a turn with a `session_id`: the session already has them, so it does not ingest the files again.
- Keep what the harness sends its model for earlier turns unchanged from turn to turn, and add only the new messages at the end. The model provider's prompt cache then covers the earlier turns, and later turns cost less and answer sooner.
- `GET /runs/{id}` may set `conversation_ended: true` when the agent closed the conversation with that turn; evalkit then sends no further user turn.
- A harness whose trajectory for a turn holds the whole session up to that turn, not only the turn's own steps, also declares `provides.session_trajectory: true`.
- An agent that asks the user through a tool, or shows the user content through one (a card, a form, a document), names those tools in `provides.user_input_tools` and `provides.shown_content_tools`, for example `"user_input_tools": ["ask_person"]`. Conversation scoring then reads each call's arguments as text shown to the user in that turn, and the answer a user-input tool returns as the user's next message, which opens a new turn. Turn numbers in scores and judge prompts count those turns, the judge sees the tool's name beside such a message (`"via": "ask_person"`), and a turn split this way has no duration of its own. A name may appear in one list only, once, without surrounding spaces.
- Each turn is polled like any run and stopped after the agent's `run_timeout_seconds`. The whole conversation has its own limit, `conversation_timeout_seconds` (default 3600, set with `evalkit agents edit --conversation-timeout`): evalkit stops the turn that is running when it runs out and starts no further turn. The limit stops the agent only: a call to the simulated user or the stop judge that is already running between turns is finished first, so a conversation can end some minutes after it.
- A conversation case is one eval run. It is stored under the last turn's run id and the conversation's `session_id`; its workspace and artifacts are the last turn's, and the run's `conversation` holds the user messages evalkit sent, the turns, why the conversation ended (`ended_by`) and each turn's run id. A `session_id` that another eval run of the agent already used fails the run.
- The run's trajectory is the last turn's when the harness declares `provides.session_trajectory`; otherwise evalkit joins every turn's trajectory into one. When a turn's trajectory cannot be read, or does not hold the reply evalkit received, evalkit adds the user message and that reply to the stored trajectory.
- A turn that runs on another model than the first completed turn does not fail the run: `notes` in the run's `conversation` says which turns differ. It also says when a conversation was too long (over 300,000 characters) to show the simulated user or the stop judge in full, or when the message or reply the stop judge checks was (over 50,000 characters).
- Conversation cases are skipped for an agent that does not declare `provides.trajectory` or whose trajectories come from traces, and golden conversation cases (`conversation.user.mode: golden`) run only in SDK runs.

## Questions during a run

An agent that stops in the middle of a run to ask its user something, such as "Which region do you want?", can have evalkit's simulated user answer, and the same run carries on. This is optional: a harness that does not declare it receives nothing new.

1. The harness declares `accepts.user_input: true`, which needs `accepts.conversation: true`.
2. In `simulated` and `hybrid` cases evalkit adds `"user_input": true` to every `POST /runs`. Without that field nobody can answer, so the run must not pause: `scripted` cases and single-question cases never send it, and evalkit stops and fails a run that pauses without it.
3. When the agent has a question, `GET /runs/{id}` answers `status: "awaiting_input"` with `pending_input`:

```json
{
  "status": "awaiting_input",
  "model": "example/model-1",
  "pending_input": {
    "id": "ask-1",
    "message": "I found sales data for two regions.",
    "questions": [
      {
        "id": "region",
        "text": "Which region do you want?",
        "options": [{"label": "Europe", "description": "27 countries"}, {"label": "US"}],
        "multi_select": false
      }
    ]
  }
}
```

4. evalkit sends the answers to `POST /runs/{id}/answer` and polls the same run again:

```json
{"id": "ask-1", "answers": [{"question_id": "region", "selected": ["Europe"]}]}
```

- `message` is what the agent has shown the user so far in the run. Send it when a question refers to it, such as a plan to approve: the simulated user sees nothing else of the running turn.
- Every question gets an answer: the labels picked in `selected`, exactly as sent, or typed `text`. A single-choice question gets one label or text; a `multi_select` one gets labels, text or both. The simulated user picks a choice when one fits and types only when none does, so be ready for text such as "not sure".
- Labels must differ within a question, and question ids within a `pending_input`. The `id` of a `pending_input` stays the same on every poll and is not used again in the run.
- Report one `pending_input` at a time. The next question is a new pause, and a run may pause 10 times; evalkit stops and fails a run that asks an eleventh time.
- An answer to a question that is already answered or no longer open must succeed and do nothing: evalkit sends the same answer again while the run still reports that question, for example after a lost connection. Any HTTP error to an answer stops the run and makes it invalid.
- The time the simulated user takes to answer counts towards `run_timeout_seconds` and the run's measured duration. An answer still being written when the limit is reached is dropped, and the run times out. Raise the limit with `evalkit agents edit --run-timeout` for an agent that asks often.
- Conversation scoring reads the trajectory, not `pauses`; only `simulator_fidelity` reads the simulated user's answers from `pauses`. Also name the tool that asks in `provides.user_input_tools` and return the user's answer as its result in the trajectory; otherwise the judges see neither the question nor the answer.
- Pauses do not count towards `max_turns`. The run's `conversation` lists them in `pauses`, each with its turn, the `message` shown with it (its last 20,000 characters), questions and answers, and on later turns `conversation.messages` holds each question as an assistant message and its answer as a user message.

## Cleanup after a run

An agent whose tools create things that outlive a session, such as a saved task or a schedule, declares `accepts.cleanup: true`. The agent then keeps its real tools in an eval run, and a later run does not find what this one left behind.

evalkit sends `POST /runs/{id}/cleanup`, without a body, once per run after it has stored the answer, trajectory and files. It does so whatever the run's status: completed, failed, cancelled or timed out. For a conversation it names the last run, and the harness covers the whole session.

- Remove what the session created. Leave alone what existed before the session, and what other sessions created.
- Keep the run itself, its trajectory and its files: re-evaluating an experiment can fetch the trajectory again.
- Cleaning a session that is already clean answers 200.
- Answer 409 while a run of the session is still going. evalkit repeats the call for up to the agent's stop grace period (`stop_grace_seconds`, default 120).
- Answer an error when something could not be removed. evalkit does not repeat the call then.
- A run keeps its place under `limits.max_concurrent_runs` until its cleanup has ended. Runs that go on at the same time can still see each other's things. Set the limit to 1 when two runs of the agent would create the same thing, for example a dataset with the same name.
- Evaluators run after the cleanup. A custom evaluator that reads your own systems no longer finds what the session created; score from the answer, trajectory and files.

A failed cleanup is logged as a warning by whatever drives the experiment, the server or the CLI; the run's status and scores stay as they are. evalkit sends no cleanup when it stops before a run's cleanup, for example because the experiment is interrupted, and does not make up for it on resume. Remove old eval sessions' leftovers on a schedule of your own as well. An action that cannot be undone, such as a sent email, needs a test account or a stand-in in eval runs.

## Already have a harness? Keep it

A harness that already emits OpenTelemetry traces can skip the trajectory endpoint: create the agent with `--trajectory-source otel --mapping FILE` and export spans to the collector with the run id it returned from `POST /runs` in the attribute the mapping's `session_id` rule names (`session.id` for OpenInference, `gen_ai.conversation.id` for GenAI). Everything else stays: server runs, `evalkit run`, the Workspace tab. The harness declares `provides.trajectory: false`. See [Tracing](tracing.md). If the harness's spans go to its own trace store instead, name it on the agent (`--trace-source`, `--project`): evalkit imports each run's session from there, and the run id must be the session id in that store.

The session evalkit polls is the `run_id` that `POST /runs` returns; there is no separate session field. A queue-backed agent whose worker opens its own session can return that session id as `run_id`, or stamp the `run_id` it returned on the job's spans in the mapping's session id attribute. Either way the ids must also work with the other `/runs/{id}` endpoints.

Moving to [SDK runs](sdk-runs.md) instead only makes sense to stop hosting the harness. A code-driven agent loses server-started runs and the Workspace tab, and `run_experiment` refuses an agent with a `harness_url`: keep one agent name and run it with `evalkit run`, rather than adding a second entry for `run_experiment`.

## Stored app runs

The server stores the [app runs](concepts.md#app-run) of a shared agent whose harness lists its runs (`provides.run_listing`).

- On the agent's schedule, every 5 minutes by default, it calls `GET /runs` for 6 hours of runs at a time, with `since` set to where its last pass stopped and `until` 6 hours later, then `GET /runs/{id}` for each run it has not stored. A harness must apply `until` and return only runs created before it: when a listing of more than 10,000 runs holds one created at or after `until`, the pass stops, stores nothing and logs "the harness ignores until". When a 6-hour listing holds more than 10,000 runs the server halves the time range and asks again, down to one minute.
- A run whose status is `completed`, `failed` or `cancelled` is stored: its trajectory as ATIF and its gauge readings. The run's page shows the readings under the header.
- A run that is still `queued` or `running` is looked at again by the next pass, for up to 24 hours after it was created.
- Runs that share a `session_id` are one stored app run. When the session gets a newer run, the stored one is replaced, so `GET /runs/{id}/trajectory` must answer each of them with the whole session.
- `created_at` is the run's own creation time, and `GET /runs` lists newest first by it. A harness that sends the session's creation time instead has its sessions' later runs missed, and long listings cut short. Send the session's time as `session_started_at`: it dates the session for `--session-since`/`--session-until` and is where the run's duration starts.
- The stored run keeps the `user_id` and `org_id` of the list item, so the runs list shows them and filters by them. A run stored without them, or without `session_started_at`, gets them when a pass lists it again; set "Store app runs since" to an earlier time to go back over old runs.
- A harness that keeps one run id per session and sets no `session_id` is stored once: later messages do not update it.
- Runs evalkit started for an experiment are not stored again.
- A pass stores at most the agent's "Runs per pass" (100 by default, 1,000 at most, `--app-runs-per-pass`) and makes one request at a time. One pass gets 10 minutes; a pass that needs longer is stopped, keeps the runs it stored, and the next one carries on. It retries a `429` or a `5xx`, waiting the time in `Retry-After` when the harness sends it. When the harness cannot be reached, or `GET /runs` keeps failing, the pass stops and the next one carries on from the same run.
- When the harness keeps answering an error other than 404 for one run, the server stores the other runs and asks for that one again on each pass. Once the run is 24 hours old, it is stored without a trajectory, with the error as the reason. Three such runs in a row stop the pass, and the next one starts from the same place and asks for them again. So while three runs in a row that are younger than 24 hours keep failing, the runs created after them are not stored; they are stored once the three are 24 hours old.
- A run stored without a trajectory because of an error is asked for again by the next pass that lists it, and does not count towards that pass's three in a row. When it fails again in a pass that stored at least one other run, it keeps its error note, its trajectory status becomes `invalid`, and no later pass reads it. When the pass stored nothing, for example while blob storage is down, the run stays as it is and the next pass starts from it again.
- A list item needs a `created_at`; one without is not stored.
- A run whose trajectory the harness answers 404 for is stored without one, and read again whenever a pass lists it.

## Checking

```bash
evalkit harness check ouragent@dev
```

runs a trivial call, exercises every declared capability and prints a pass/fail table. With `accepts.cleanup` it cleans up every run it started, the first one twice. With `accepts.conversation` it also sends two user turns in one session: the row fails when `provides.trajectory` is false, the first turn returns no `session_id`, the second reuses the run id or returns another session, or a turn does not complete, and warns when the model changes between turns or the second turn's trajectory holds fewer than two user steps although `provides.session_trajectory` is declared. For a harness agent whose trajectory source is `otel` the trajectory row reads "from traces" and a session row reports the collected spans.
