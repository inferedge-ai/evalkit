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
| `POST /runs/{id}/stop`                                | cancel a run that hit its time limit                                                  | `accepts.stop`            | timed-out runs keep running on the harness                                                                     |

`POST /runs` takes JSON, or multipart when the case has fixture files and the harness accepts `files` but not `file_urls`. Run status moves through `queued`, `running`, then one of `completed`, `failed`, `cancelled`.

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
- Each turn is polled like any run and stopped after the agent's `run_timeout_seconds`. The whole conversation has its own limit, `conversation_timeout_seconds` (default 3600, set with `evalkit agents edit --conversation-timeout`): evalkit stops the turn that is running when it runs out and starts no further turn. The limit stops the agent only: a call to the simulated user or the stop judge that is already running is finished first, so a conversation can end some minutes after it.
- A conversation case is one eval run. It is stored under the last turn's run id and the conversation's `session_id`; its workspace and artifacts are the last turn's, and the run's `conversation` holds the user messages evalkit sent, the turns, why the conversation ended (`ended_by`) and each turn's run id. A `session_id` that another eval run of the agent already used fails the run.
- The run's trajectory is the last turn's when the harness declares `provides.session_trajectory`; otherwise evalkit joins every turn's trajectory into one. When a turn's trajectory cannot be read, or does not hold the reply evalkit received, evalkit adds the user message and that reply to the stored trajectory.
- A turn that runs on another model than the first completed turn does not fail the run: `notes` in the run's `conversation` says which turns differ. It also says when a conversation was too long (over 300,000 characters) to show the simulated user or the stop judge in full, or when the message or reply the stop judge checks was (over 50,000 characters), and when the stop judge said the `success_condition` was met but its quotes did not show it.
- Conversation cases are skipped for an agent that does not declare `provides.trajectory` or whose trajectories come from traces, and golden conversation cases (`conversation.user.mode: golden`) run only in SDK runs.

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

runs a trivial call, exercises every declared capability and prints a pass/fail table. With `accepts.conversation` it also sends two user turns in one session: the row fails when `provides.trajectory` is false, the first turn returns no `session_id`, the second reuses the run id or returns another session, or a turn does not complete, and warns when the model changes between turns or the second turn's trajectory holds fewer than two user steps although `provides.session_trajectory` is declared. For a harness agent whose trajectory source is `otel` the trajectory row reads "from traces" and a session row reports the collected spans.
