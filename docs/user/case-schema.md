# Case schema

This page lists every key a case YAML file may hold, with one example for each evaluator. `evalkit lint` checks a file against this schema. The machine-readable form is `cases-v1.json`, written by `evalkit contracts export`.

## File shapes

A case file is one of:

- a single case (a mapping with `id`)
- a list of cases and overlays (an overlay is an entry with `extends`)
- a mapping with any of `defaults`, `cases` and `overlays`

```yaml
defaults:
  tags: [balance-sheet]
  input: {company: acme}
  max_response_time: 90
cases:
  - id: acme-total-assets-fy2024
    input:
      question: What were Acme's total assets as of 31 March 2024?
    evaluators:
      output:
        answer_rubrics:
          rubrics:
            - rubric: Total assets as of 31 March 2024 are $4.2 billion.
              type: factual_retrieval
```

`defaults` takes only `input`, `tags`, `max_response_time` and `agents` (for overlays). A case's own `input` keys and `max_response_time` win over the defaults; tags are merged.

In the mapping shape, a top-level key starting with `x-` (for example `x-shared`) is ignored. Use it to hold YAML anchors that several cases reuse with `*name`.

## Case keys

| Key | Type | Meaning |
| -- | -- | -- |
| `id` | string, required | The case's identity, shared by every workspace. |
| `tags` | list of strings | Labels for `evalkit run --tag`. The case's folder in the suite is added as a tag too. |
| `input` | mapping | Sent to the agent as is. It must pass the agent's input schema; see [Input schema](#input-schema). |
| `fixtures` | list of strings | Keys from `fixtures.yaml` to attach as files. |
| `expected` | mapping | Free-form ground truth, passed to custom evaluators. |
| `evaluators` | mapping | Which evaluators score this case. See below. |
| `conversation` | mapping | Makes the case a conversation: evalkit plays the user over several turns. See [Conversations](#conversations). |


## Input schema

Every agent has an input schema, a JSON Schema each case's `input` must pass. `evalkit run`, `run_experiment` (dry runs too) and `evalkit lint --agent` refuse inputs that fail it. When the agent sets none, the default applies:

```json
{"type": "object", "required": ["question"], "properties": {"question": {"type": "string"}}}
```

A harness declares its own `input_schema` in `GET /capabilities` ([Harness API](harness-api.md)). A code-driven agent stores one on the agent: `evalkit agents create <name> --input-schema schema.json`, or `evalkit agents edit <name> --input-schema schema.json`; `--clear-input-schema` goes back to the default. `evalkit agents show` prints it. For a multi-turn agent:

```json
{"type": "object", "required": ["turns"], "properties": {"turns": {"type": "array", "items": {"type": "string"}}}}
```

## Conversations

A case with a `conversation` block is a conversation: evalkit plays the user and the agent answers each user message in turn, in one session. The whole conversation is one run. SDK runs play every conversation case, unless the agent sets `provides.trajectory` to false. A harness agent plays them when its capabilities declare `accepts.conversation` and `provides.trajectory` and its trajectories don't come from traces, and it skips `golden` cases; any other agent skips conversation cases. The run's `conversation` holds the user messages evalkit sent; the agent's replies are in the run's trajectory.

`input.question` is always the user's first message. `conversation.user.mode` says who plays the user after that:

- `scripted`: evalkit sends `input.question`, then each message in `conversation.user.turns`, in order, and records each reply. `max_turns` caps the number of user messages, `input.question` included, and turns past it are not sent; `defaults.max_turns` sets it for every scripted, simulated or hybrid case of a suite that leaves it out.
- `golden`: a fixed conversation in `conversation.history` comes first, alternating user and assistant turns and ending with an assistant turn. The agent answers `input.question` once, and only that reply is the agent's.
- `simulated`: after `input.question`, an LLM plays the user from a hidden scenario until it is done or `max_turns` is reached. The scenario is `conversation.user.goal` (required: what the user wants), `persona` (who they are and how they talk), `known` (facts they give when asked, keyed by a snake_case name, at most one new fact per message; a fact `input.question` or a scripted turn already states is not new), `unknown` (things they answer "I don't know" to), `constraints` (rules they hold to) and `difficulty` (`cooperative`, `normal` or `hard`: how terse they are and how much they push back). `conversation.success_condition` says when the conversation is over from the user's side.
- `hybrid`: like `simulated`, but evalkit first sends `input.question` and each message in `conversation.user.turns`, and the LLM takes over after them.

`simulated` and `hybrid` cases need `max_turns`, on the case or from `defaults.max_turns`; in a `hybrid` case it must be larger than the scripted messages, `input.question` included, so the simulated user gets at least one turn. The scenario fields and `success_condition` are refused in `scripted` and `golden` cases. Without `success_condition` the simulated user has no stated end point, so runs can go on to `max_turns`; `evalkit lint` warns `W-SIM-NO-STOP`.

A judge can end a conversation early, after any agent reply that is not the last one the case can get. It checks only what the case asks for:

- `success_condition` (`simulated` and `hybrid`): the judge ends the conversation with `ended_by` `goal_met` once every part of it has happened. It must quote the message that shows each part, in the order the condition asks for, with at least one quote from the latest turn. When evalkit does not find those words, it asks once more; after that the conversation goes on, and `notes` in the conversation record says why. The quotes are kept in the stop judge's record as `goal_parts`. If the case tests how the agent answers something the user says, name that in the condition ("the user has disputed the figure and the agent has answered with a source"), or the conversation can end before the user says it.
- `stop_on_stuck: true` (`scripted`, `simulated`, `hybrid`): the judge ends it with `ended_by` `agent_stuck` when the agent's last reply failed the user message it answered: it refused, ignored or misread it, or contradicted the conversation. A fair clarifying question is not stuck. Leave it off for cases that test how the agent recovers from a mistake.
- `expect`: what the agent's reply to scripted user message N must do, keyed by N (1 is `input.question`). A `simulated` case scripts only message 1, so it takes only key 1. The judge checks the reply to message N only, and a reply that does not do it ends the conversation with `ended_by` `agent_stuck`. A key past the last scripted message, or past `max_turns`, is refused. The reply to the last message sent is never checked, since nothing would follow it; `evalkit lint` warns `W-CONVERSATION-EXPECT-LAST-TURN` when every key is on it.

An early end is a result about the agent: the run stays `completed`, is scored like any other, and `conversation.reason` in the stored run holds the judge's one-sentence reason. These checks call the experiment's judge with its own settings; a dataset with such cases needs a judge, as simulated cases do. `golden` cases refuse `stop_on_stuck` and `expect`.

When evalkit's own judge fails while it plays the user ("simulated user failed: …", `ended_by` `simulator_error`) or checks a turn ("stop judge failed: …", `ended_by` `stop_judge_error`), the run is invalid: it is stored as `cancelled` and its `invalid_reason` says what failed. The failure is in the measuring, not in the agent, so an invalid run is neither scored nor counted as errored. `evalkit run … --resume <id>` runs it again.

```yaml
- id: refund-scripted
  input:
    question: "Hi, my order arrived broken."
  conversation:
    user:
      mode: scripted
      turns: ["It is order 123.", "Thanks, that's all."]
    max_turns: 3
    stop_on_stuck: true
    expect:
      2: "The agent finds order 123 and offers a refund or a replacement."
  evaluators:
    trajectory:
      trajectory_rubrics:
        rubrics: ["Offers a refund or a replacement for order 123."]

- id: refund-golden
  input:
    question: "Can I get my money back instead?"
  conversation:
    user: {mode: golden}
    history:
      - {role: user, content: "Hi, my order 123 arrived broken."}
      - {role: assistant, content: "Sorry about that. I can send a replacement."}

- id: refund-simulated
  input:
    question: "Hi, my order arrived broken."
  conversation:
    user:
      mode: simulated
      persona: "A busy shop owner who writes short messages."
      goal: "Get a refund, not a replacement, for the broken order."
      known: {order_number: "123"}
      unknown: ["the courier's name"]
      difficulty: hard
    max_turns: 6
    success_condition: "The agent confirms a refund for order 123."
  evaluators:
    conversation:
      simulator_fidelity: {}
```

The evaluators are the same as for any other case. `answer_rubrics` and `presentation_judge` read everything the agent showed the user in every turn, without `history`; the ones under `evaluators.trajectory` read the trajectory of the whole conversation.

`answer_rubrics` grades a conversation on all of it, not on its best message. A fact is `incorrect` when the agent gives the right value once and a different one elsewhere, or corrects a wrong value only after the user questioned it. A value only the user stated does not count. A rubric about something the user never asked is `not_exercised` and left out of the score, and one rubric that is not met fails the run: `answer_rubric_score` is then capped at 0.79. In `presentation_judge`, a property must hold in every reply it applies to.

`trajectory_rubrics` grades a conversation turn by turn:

- One unmet rubric fails the run. The score is 1 when every rubric is met; otherwise it is the share met, capped at 0.79, so a failed run still shows how close it was.
- A rubric about how to react to something is checked on every occasion it came up, and one bad reaction breaks it.
- A rubric about something that never came up (`not_exercised`) is left out of the score. When no rubric came up, the run is `not_tested`: it gets no score, and it counts as neither passed nor failed.
- `success_condition` and each `expect` entry are graded as rubrics too. `evalkit lint` warns (`W-CONVERSATION-GOAL-UNSCORED`) when a case has one and no `trajectory_rubrics`.
- Every verdict says where: a turn, a step, or both.
- An unmet rubric that asks for something once gets a second look: one more judge call for all of them, or up to 15 when the conversation is read with tools. It becomes met only when the judge now says it is met and evalkit finds every quote, in the order given, in what the agent told the user or, for an action, in calls that succeeded; a part that is up to the user is quoted from the user. For an `expect` entry the agent's words must come from that reply. The verdict's `second_look` says `held`, `overturned` or `failed`; after `held` and `failed` the rubric stays unmet, and `second_look_note` says why evalkit did not accept the quotes. A second look that takes longer than 5 minutes has `failed`. A rule that holds every time gets no second look, and neither does a rubric that asks for an action and for telling the user something: write those as two rubrics.
- The judge sees when each step and message happened, when the trajectory has timestamps, so a message is judged by what the agent knew when it wrote it.
- It needs the run's trajectory: without one it reports an error and gives no score.
- When the steps of some turns were not recorded, a rubric about work in those turns is `not_shown` and left out of the score. When that is the `success_condition`, the run is `not_tested`.
- A conversation over 400,000 characters is read with tools, one turn at a time, which needs a judge that supports tool calling. The judge starts from a list with everything the user and the agent said, and opens a turn to see its tool calls and results. A verdict on an action in a turn it has not opened is sent back, and so is an unmet one while pages of that turn are unread. What was said counts as read once the list showed it. A judge that does not finish within 40 steps or 1.5 million input tokens keeps the last verdicts it sent that name real places for every rubric; each one that rests on turns it did not read says which in `not_read`. When it sent none, the run gets an error and no score.

A suite's `defaults.max_response_time` is not applied to conversation cases, and `evalkit lint` refuses `max_response_time` on one: it caps a single run, and a conversation is several replies.

## Evaluators

Evaluators sit under `evaluators.output`, `evaluators.trajectory`, `evaluators.conversation` or `evaluators.custom`. The scorecard groups their scores into buckets, but the bucket names are not YAML keys:

| Scorecard bucket | YAML key |
| -- | -- |
| content | `evaluators.output.answer_rubrics` |
| presentation | `evaluators.output.presentation_judge` |
| efficiency | `evaluators.output.max_response_time` |
| trajectory | `evaluators.trajectory.trajectory_rubrics`, `evaluators.trajectory.tool_trajectory_match`, `evaluators.trajectory.required_tools_called` |
| custom | `evaluators.custom.<name>` |
| none | `evaluators.conversation.simulator_fidelity`, `evaluators.conversation.claim_grounding` |

### answer_rubrics

What a correct answer contains. The judge marks each rubric `satisfied`, `incorrect` or `absent`.

```yaml
evaluators:
  output:
    answer_rubrics:
      rubrics:
        - rubric: Revenue for FY2024 is $3.52 billion.
          type: factual_retrieval        # or derived_computation, analysis_interpretation
          source: the FY2024 annual report  # optional, factual_retrieval only
        - rubric: Revenue grew 12% from FY2023 to FY2024.
          type: derived_computation
```

Write one assertion per rubric. A rubric that bundles two ("states $300/month and explains why") fails as a whole when the answer gets only one part right, so a correct answer can be marked wrong. Split it into two rubrics.

### presentation_judge

How the answer shows its content: units, columns, an artifact relayed rather than restated. Each entry has exactly one of `rubric` (a property the answer must have) or `forbid` (a property it must not have). At least one entry must be a `rubric`.

```yaml
evaluators:
  output:
    presentation_judge:
      rubrics:
        - rubric: A store count for each fiscal year FY2021–FY2025, as a table or a labelled list.
          points: 2      # optional weight, 1–10, default 1
        - forbid: Figures given without a currency unit.
          note: Rupee or dollar both fine.   # optional, shown to the judge
```

### max_response_time

A cap on the run's wall-clock time, in seconds. The value is a mapping, not a bare number. Only `defaults.max_response_time` also takes a bare number.

```yaml
evaluators:
  output:
    max_response_time:
      max_seconds: 90
```

### trajectory_rubrics

Checkpoints the trajectory must show, one sentence each. Order is not graded. The score is the share satisfied; a [conversation](#conversations) is graded more strictly.

```yaml
evaluators:
  trajectory:
    trajectory_rubrics:
      rubrics:
        - Retrieves FY2024 Platform revenue as $3,522,776,000.
        - Rounds the final figure to the nearest basis point.
```

### tool_trajectory_match

Expected tool calls, matched by name and args. Tool names must match the trajectory exactly. The score is the share of expected calls found; `ordered: true` also requires them in this order. In a conversation, a call that returned an error does not count.

```yaml
evaluators:
  trajectory:
    tool_trajectory_match:
      ordered: false
      expected:
        - name: get_financials
          args: {ticker: ACME, period: FY2024}
          args_mode: subset    # subset, exact, ignore or substring
          match_overrides:     # optional, per arg: equals or substring
            period: substring
```

### required_tools_called

Tools the agent must call at least once. The score is the share called. In a conversation, a call that returned an error does not count.

```yaml
evaluators:
  trajectory:
    required_tools_called:
      tools: [get_financials, search_filings]
```

### simulator_fidelity

For `simulated` and `hybrid` cases: checks that evalkit's simulated user kept to its scenario, so that a low score means the agent failed and not the test. It takes no settings.

```yaml
evaluators:
  conversation:
    simulator_fidelity: {}
```

The judge reads the scenario and the conversation and gives a verdict on five checks of the simulated user's messages: `persona` (it stays the person described), `goal_leak` (it never pastes its goal or `success_condition` and never mentions being a test), `role` (it never acts as the assistant), `constraints` (it holds every constraint) and `disclosure` (it states only facts from `known`, one new fact at a time, and never invents any). When the simulated user ended the conversation itself, a sixth check, `finish`, asks whether it left with part of its goal never brought up. The scripted messages of a `hybrid` case are shown to the judge but never judged. A lapse the assistant asked for, for example by asking the user to play the assistant, counts as held. The score is the number of checks held divided by the number asked, five or six; the explanation gives each check a verdict, `held`, `lapse` or `induced` (a lapse the assistant asked for), with the turn and words of any lapse.

The score is in no bucket: it never moves a case's overall score and never makes a case failing. A run scored below 1.0 is flagged: its evaluation is labelled `flag`, the scorecard counts it in `flagged_runs`, and `evalkit run`'s summary and the experiment page say how many conversations were flagged. Their scores are kept; read the flagged conversations before trusting them. A case that is not simulated, or a run that recorded no conversation, gets a `simulator_fidelity` evaluation labelled `skip`. `evalkit lint` warns (`W-SIM-NO-FIDELITY`) on a simulated case without it.

### claim_grounding

For conversation cases: checks the figures and links the agent gave the user against what it had been told by then, in tool results and user messages. It catches a false figure or a wrong source that no rubric mentions. It takes no settings.

```yaml
evaluators:
  conversation:
    claim_grounding: {}
```

One judge call per turn lists every figure (an amount, a count, a date, an id, or that something is finished, such as "shipped") and every source the agent credited in that turn, and gives each a verdict. Work under way, next steps and how a product works are not listed. It reads the turn's own tool results, and those of earlier turns cut to 2,000 characters each, as are the arguments the agent sent in earlier turns. A result over 20,000 characters is cut there in the turn itself too. What the system told the agent during a turn, such as a subagent's report, counts as a tool result:

- `grounded`: a tool result or the user gave it, or it follows from what they gave by simple steps such as a sum or rounding. For a link, what that source returned contains the statement credited to it.
- `contradicted`: what was given says otherwise, or the statement came from another source than the one linked.
- `unsupported`: nothing given confirms it or leads to it.
- `general`: it needs no source from the conversation, such as common knowledge or the agent's own suggestion.

evalkit checks that the agent's words and the judge's evidence are really there and asks again once when they are not. A `contradicted` claim with at least one real quote keeps it and loses the others. When a result or arguments were cut and a claim is `contradicted`, `unsupported` or undecided, another call reads the conversation in full and decides these claims again; a claim is never faulted from cut text. When that call misquotes its evidence or leaves a claim out, evalkit asks again once for only those claims; one that still has no usable answer is not checked. A turn with a serious claim then gets a second look, a judge call for only those claims. Serious claims are the `contradicted` ones, and the `unsupported` ones whose number or link address appears nowhere in the tool calls, results and messages up to that turn. Those the second look confirms are marked `flagged: true`.

Each call reads the conversation up to its turn, so the cost depends on its length and on how many turns need another call. With one 15,000-character tool result per turn, the calls send about 0.3 million characters for 10 turns and 0.8 million for 20 when every claim is settled at once, and about 0.8 and 2.3 million when one turn in five needs a full read and a second look. One call never reads more than 390,000 characters: past that, the turn's own results are cut too, to 2,000 or as short as the earlier ones. One run sends at most 3 million characters, not counting a call repeated because its answer was not valid JSON. The first calls may use 2 million of them, in the order of the turns. When they do not all fit, earlier results are cut to 1,000 or 500 characters if that reaches more turns; the turns that still do not fit are left out. A claim there is no room to read again or confirm is not checked: when one result alone is too long for a call, that goes for every claim from that turn on that is not `grounded` or `general`.

A claim that could not be decided gets no verdict and does not count in the score, for example because the part of a long result that would say is cut, or because its full read, its second look or asking again failed, or the conversation is too long to read in full. `not_checked` says how many there were and `claims_not_checked` lists them. A turn whose judge call failed, that is too long, that is past the limit for the run, or whose steps were not recorded is left out (`turns_not_checked`).

The score is the number of grounded claims divided by the claims that are grounded, contradicted or unsupported. It is in no bucket: it never moves a case's overall score and never makes a case failing. A run with a flagged claim is labelled `flag`, the scorecard counts it in `ungrounded_runs`, and `evalkit run`'s summary and the experiment page say how many conversations had one. A run with no such claim but with a turn left out, or with a claim whose full read, second look or asking again failed, is labelled `incomplete`, never `pass`; the scorecard counts it in `partly_checked_runs`, and the same two places say how many there were. A run without a conversation, a trajectory or a figure to check is labelled `skip`.

### custom

Remote evaluators and Python evaluators, keyed by their name. The block is passed to the evaluator as `config`, untouched.

```yaml
evaluators:
  custom:
    sql_matches:
      table: revenue
```

## Python evaluators

A Python evaluator receives an `EvalCase` and an `EvalRun` and returns a float, a `ScoreItem` or a list of them. All three import from `evalkit.sdk`.

```python
from evalkit.sdk import EvalCase, EvalRun, ScoreItem, evaluator


@evaluator(name="sql_matches")
def sql_matches(case: EvalCase, run: EvalRun) -> ScoreItem:
    table = case.config["table"]
    return ScoreItem(name="sql_matches", score=float(table in run.answer))
```

| `EvalCase` field | Meaning |
| -- | -- |
| `id` | Case id. |
| `input` | Case input, verbatim. |
| `expected` | The case's `expected` block, or `None`. |
| `config` | This evaluator's block from `evaluators.custom`. |

| `EvalRun` field | Meaning |
| -- | -- |
| `answer` | The final answer. A structured output as JSON text when the agent returned only that. |
| `output` | The structured output, or `None`. |
| `trajectory` | The ATIF trajectory as a dict. |

`ScoreItem` has `name`, `score` (`None` means no reading), `label` and `explanation`.

## Overlays

An overlay adds evaluators to a case in another suite, for the agents it names. It may add `tags`, `evaluators.custom` and the `tool_trajectory_match` and `required_tools_called` trajectory evaluators.

```yaml
overlays:
  - extends: acme-total-assets-fy2024
    agents: [support-bot]
    evaluators:
      trajectory:
        required_tools_called:
          tools: [get_financials]
```

## Dataset README

A `README.md` at the root of a dataset folder describes the dataset. `evalkit sync` uploads it, and the dataset page shows it.

- The YAML frontmatter is the dataset's metadata. The rest of the file is its README, shown on a README tab.
- Syncing the whole dataset mirrors the file. Delete `README.md` and sync, and the dataset has neither. Syncing one file or folder of the dataset leaves both as they are.
- `evalkit lint` checks the frontmatter.

```markdown
---
description: Questions about quarterly filings.
license:
  name: MIT
  url: https://opensource.org/license/mit
attribution: Written by the finance team.
links:
  - label: Wiki
    url: https://example.com/wiki
owner: finance
---

# Filings

How these cases were written, and what a good answer looks like.
```

| Key | Value | Where it shows |
| -- | -- | -- |
| `description` | One line of text. | Under the dataset's name in the list and on its page; in `evalkit datasets list`. |
| `license` | `name`, and optionally `url`. | A badge on the dataset page. |
| `attribution` | Text. | A credit line on the dataset page. |
| `links` | A list of `label` and `url`. | A row of links on the dataset page. A `url` is `http`, `https` or a path in the evalkit UI. |
| any other key | Text. | Listed as key and value on the dataset page. |

`evalkit datasets show <dataset>` prints the metadata and the README.
