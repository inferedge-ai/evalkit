import json
from datetime import datetime
from typing import Literal

from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for
from pydantic import BaseModel, ConfigDict, Field, model_validator


class HarnessModel(BaseModel):
    model_config = ConfigDict(extra="allow")


DEFAULT_INPUT_SCHEMA: dict = {
    "type": "object",
    "required": ["question"],
    "properties": {"question": {"type": "string"}},
}


def input_errors(schema: dict, run_input: dict) -> list[str]:
    validator_cls = validator_for(schema)
    validator = validator_cls(schema)
    errors = sorted(validator.iter_errors(run_input), key=lambda e: list(e.absolute_path))
    return [
        f"{'/'.join(str(part) for part in e.absolute_path) or '<root>'}: {e.message}"
        for e in errors
    ]


def answer_text(answer: str | None, output: dict | None) -> str:
    if answer is not None:
        return answer
    return json.dumps(output, sort_keys=True, ensure_ascii=False)


class Provides(HarnessModel):
    trajectory: bool = Field(
        default=False, description="Can serve GET runs/{id}/trajectory at all."
    )
    tool_calls: bool = Field(default=False, description="Trajectory reliably contains tool calls.")
    thinking: bool = Field(
        default=False, description="Trajectory reliably contains reasoning content."
    )
    token_usage: bool = Field(default=False, description="Trajectory carries per-step token usage.")
    artifacts: bool = Field(
        default=False, description="Run status reports artifacts the agent produced."
    )
    workspace: bool = Field(default=False, description="Files endpoints are implemented.")
    run_listing: bool = Field(
        default=False,
        description="GET /runs (list) is implemented. Powers the sessions browser.",
    )
    session_trajectory: bool = Field(
        default=False,
        description="The trajectory of a run in a conversation holds the whole session up "
        "to that turn, not only the turn's own steps.",
    )
    user_input_tools: list[str] = Field(
        default_factory=list,
        description="Tools through which the agent asks the user and gets an answer back. "
        "evalkit scores each call's arguments as content shown to the user, and the call's "
        "result as the user's next message, which starts a new turn.",
    )
    shown_content_tools: list[str] = Field(
        default_factory=list,
        description="Tools through which the agent shows the user content outside its reply, "
        "such as a card or a document. evalkit scores each call's arguments as content "
        "shown to the user in that turn.",
    )

    @model_validator(mode="after")
    def _check_user_facing_tools(self) -> "Provides":
        for names in (self.user_input_tools, self.shown_content_tools):
            for name in names:
                if not name.strip() or name != name.strip():
                    raise ValueError(
                        f"user-facing tool name {name!r} must not be empty or padded with spaces"
                    )
            if len(set(names)) != len(names):
                raise ValueError(f"user-facing tools {names} name a tool more than once")
        both = sorted(set(self.user_input_tools) & set(self.shown_content_tools))
        if both:
            raise ValueError(
                f"tools {both} are in both user_input_tools and shown_content_tools: "
                "declare each in one"
            )
        return self


class Accepts(HarnessModel):
    files: bool = Field(default=False, description="POST /runs accepts multipart file attachments.")
    file_urls: bool = Field(
        default=False,
        description="POST /runs (JSON body) accepts `files: [{name, url}]` and the harness "
        "fetches each url itself. Preferred over multipart when both are declared. The url "
        "is evalkit's blob store url plus the object key (e.g. s3://bucket/fixtures/<key>); "
        "the harness must have access to it.",
    )
    model_override: bool = Field(default=False, description="POST /runs honours the 'model' field.")
    stop: bool = Field(default=False, description="POST /runs/{id}/stop is implemented.")
    conversation: bool = Field(
        default=False,
        description="POST /runs honours `conversation`: each user turn of a conversation "
        "is its own run in one harness session, and RunCreated carries that session's id.",
    )
    user_input: bool = Field(
        default=False,
        description="The agent can pause a run to ask its user something: GET /runs/{id} "
        "reports `awaiting_input` with the question, and POST /runs/{id}/answer is "
        "implemented. Needs `conversation`.",
    )
    cleanup: bool = Field(
        default=False,
        description="POST /runs/{id}/cleanup is implemented: it removes what the run's session "
        "created that outlives it, and keeps the run's trajectory and files.",
    )

    @model_validator(mode="after")
    def _user_input_needs_conversation(self) -> "Accepts":
        if self.user_input and not self.conversation:
            raise ValueError("accepts.user_input needs accepts.conversation")
        return self

    @property
    def file_input(self) -> bool:
        return self.file_urls or self.files


class Limits(HarnessModel):
    max_concurrent_runs: int | None = Field(
        default=None,
        description="Harness-side cap. evalkit uses min(this, its own config).",
    )


class Capabilities(HarnessModel):
    contract_version: str = Field(
        default="v1", description="Harness API version this harness implements."
    )
    agent: str = Field(description="Harness's own name for itself. Informational.")
    revision: str | None = Field(
        default=None,
        description="Optional. Git commit SHA of the deployed harness; evalkit "
        "records it on the experiment so results are traceable to a build.",
    )
    branch: str | None = Field(
        default=None, description="Optional. Git branch the deployed harness was built from."
    )
    input_schema: dict | None = Field(
        default=None,
        description="Optional. JSON Schema (draft 2020-12 unless `$schema` says otherwise) "
        "of the run input this agent accepts. Excludes `files`, which evalkit sends "
        "separately. When absent, evalkit assumes the default question-and-answer schema: "
        "an object with a required string `question`. evalkit checks case inputs against "
        "the declared or default schema before running an experiment and in "
        "`evalkit lint --agent`.",
    )
    check_input: dict | None = Field(
        default=None,
        description="Optional. The run input `evalkit harness check` sends. Must pass "
        "input_schema, or the default question-and-answer schema when none is declared.",
    )
    provides: Provides = Field(default_factory=Provides)
    accepts: Accepts = Field(default_factory=Accepts)
    limits: Limits = Field(default_factory=Limits)

    @property
    def effective_input_schema(self) -> dict:
        return self.input_schema or DEFAULT_INPUT_SCHEMA

    @model_validator(mode="after")
    def _schema_and_check_input_agree(self) -> "Capabilities":
        if self.input_schema is not None:
            try:
                validator_for(self.input_schema).check_schema(self.input_schema)
            except SchemaError as exc:
                raise ValueError(f"input_schema is not a valid JSON Schema: {exc.message}") from exc
        if self.check_input is not None:
            errors = input_errors(self.effective_input_schema, self.check_input)
            if errors:
                raise ValueError(f"check_input fails input_schema: {errors[0]}")
        return self


class RunMetadata(HarnessModel):
    experiment_id: str | None = Field(
        default=None,
        description="Experiment id, so eval traffic is distinguishable and traceable.",
    )
    case_id: str | None = Field(default=None, description="Case id for the harness's records.")
    repetition: int | None = Field(default=None, description="Repetition number, 1-based.")
    turn: int | None = Field(
        default=None, description="User turn number in a conversation, 1-based."
    )


class FileRef(HarnessModel):
    name: str = Field(description="File name to present to the agent — the fixture key.")
    url: str | None = Field(
        default=None,
        description="Where the harness fetches the bytes from. Present on a JSON request "
        "(accepts.file_urls); absent on multipart, where the bytes arrive as the part with "
        "this name. Opaque to evalkit's experiment runner; the UI still serves the same "
        "fixture via GET /api/fixtures/{name}.",
    )
    context: str | None = Field(
        default=None,
        description="What the file holds, from the suite's fixture registry. evalkit no "
        "longer prepends it to input.question; show it to the agent however suits it.",
    )


class ConversationMessage(HarnessModel):
    role: Literal["user", "assistant"] = Field(description="Who wrote the message.")
    content: str = Field(description="The message text.")


class RunConversation(HarnessModel):
    session_id: str | None = Field(
        default=None,
        description="The harness session to continue, as RunCreated returned it on the "
        "first turn. Absent on the first turn: the harness starts a new session.",
    )
    messages: list[ConversationMessage] = Field(
        min_length=1,
        description="The whole conversation so far, oldest first. The last message is the "
        "user turn this run answers.",
    )

    @model_validator(mode="after")
    def _ends_with_a_user_message(self) -> "RunConversation":
        if self.messages[-1].role != "user":
            raise ValueError("the last message of a conversation must be a user message")
        return self


class RunRequest(HarnessModel):
    input: dict = Field(
        description="The case input, verbatim; evalkit never rewrites it. Free-form "
        "object (see capabilities.input_schema); the harness maps it "
        "onto its own invocation. In a conversation every turn sends the same input, the "
        "case's fixed context; the dialogue is in `conversation.messages`."
    )
    conversation: RunConversation | None = Field(
        default=None,
        description="Optional. Only sent if accepts.conversation: the conversation this run "
        "continues, ending with the user turn to answer.",
    )
    user_input: bool = Field(
        default=False,
        description="Optional. Only sent, as true, if accepts.user_input and evalkit's "
        "simulated user can answer: this run may pause with status `awaiting_input`. "
        "Without it the run must never pause.",
    )
    model: str | None = Field(
        default=None, description="Optional. Only sent if accepts.model_override."
    )
    metadata: RunMetadata | None = Field(
        default=None,
        description="Optional, for the harness's own records. The harness may ignore it.",
    )
    files: list[FileRef] | None = Field(
        default=None,
        description="Optional. The case's fixture files, each with its context. On a JSON "
        "request (accepts.file_urls) each carries the url to fetch; on multipart it is in "
        "the payload part without urls, next to one file part per entry.",
    )


class RunCreated(HarnessModel):
    model_config = ConfigDict(extra="allow", coerce_numbers_to_str=True)

    run_id: str = Field(
        description="The harness's own identifier — typically its session id. "
        "Key for every other endpoint."
    )
    session_id: str | None = Field(
        default=None,
        description="The harness session this run belongs to. A harness that accepts "
        "conversations returns it for every request that carries one; evalkit sends it "
        "back on the next turn and ends the conversation when it is missing.",
    )


class ArtifactRef(HarnessModel):
    name: str = Field(description="Artifact display name.")
    path: str | None = Field(
        default=None, description="Workspace path, fetchable via the files endpoint."
    )
    content_type: str | None = Field(default=None, description="MIME type, if known.")


class QuestionOption(HarnessModel):
    label: str = Field(
        pattern=r"\S",
        description="The choice as the user sees it. An answer names a choice by its label.",
    )
    description: str | None = Field(
        default=None, description="Optional. What picking this choice means."
    )


class InputQuestion(HarnessModel):
    id: str = Field(pattern=r"\S", description="Unique within its pending input.")
    text: str = Field(pattern=r"\S", description="The question as the user sees it.")
    options: list[QuestionOption] = Field(
        default_factory=list,
        description="The choices, each with its own label. The user may type an answer "
        "instead; without choices they always do.",
    )
    multi_select: bool = Field(default=False, description="The user may pick several choices.")

    @model_validator(mode="after")
    def _labels_are_unique(self) -> "InputQuestion":
        labels = [option.label for option in self.options]
        if len(set(labels)) != len(labels):
            raise ValueError(f"question {self.id!r} has two options with the same label")
        return self


class PendingInput(HarnessModel):
    id: str = Field(
        pattern=r"\S",
        description="Names this pause. The same on every poll until it is answered, and "
        "never used again in the run.",
    )
    message: str | None = Field(
        default=None,
        description="What the agent has shown the user so far in this run. Send it when a "
        "question refers to it, such as a plan to approve: the user sees nothing else.",
    )
    questions: list[InputQuestion] = Field(
        min_length=1, description="What the agent asks, all answered together."
    )

    @model_validator(mode="after")
    def _question_ids_are_unique(self) -> "PendingInput":
        ids = [question.id for question in self.questions]
        if len(set(ids)) != len(ids):
            raise ValueError(f"pending input {self.id!r} has two questions with the same id")
        return self


class QuestionAnswer(HarnessModel):
    question_id: str = Field(description="The id of the question this answers.")
    selected: list[str] = Field(
        default_factory=list,
        description="The labels picked, exactly as sent. At most one unless `multi_select`.",
    )
    text: str | None = Field(
        default=None,
        description="What the user typed instead of a choice, or next to the choices of a "
        "`multi_select` question.",
    )


class InputAnswer(HarnessModel):
    id: str = Field(description="The id of the pending input this answers.")
    answers: list[QuestionAnswer] = Field(description="One answer per question.")


class RunStatus(HarnessModel):
    status: Literal["queued", "running", "awaiting_input", "completed", "failed", "cancelled"] = (
        Field(
            description="Run state. evalkit polls until terminal or timeout. `awaiting_input` "
            "only for a run whose request set `user_input`."
        )
    )
    pending_input: PendingInput | None = Field(
        default=None,
        description="What the agent asks its user. Present exactly when status is "
        "`awaiting_input`, one at a time.",
    )
    answer: str | None = Field(
        default=None,
        description="Final user-visible answer. A completed run carries this, `output`, or both.",
    )
    output: dict | None = Field(
        default=None,
        description="Optional. The agent's structured result, for agents that return "
        "typed data. A completed run carries this, `answer`, or both.",
    )
    model: str = Field(
        description="Required. The model this run executes on — the requested "
        "model when honoured, otherwise the harness's own default. evalkit "
        "records it as the experiment's model and prefers it over the request.",
    )
    artifacts: list[ArtifactRef] | None = Field(
        default=None, description="Optional. Files the agent produced as deliverables."
    )
    error: str | None = Field(
        default=None,
        description="Message when status=failed. A completed run may also carry a "
        "non-fatal error (e.g. partial answer).",
    )
    conversation_ended: bool = Field(
        default=False,
        description="Optional. In a conversation, true when the agent closed the "
        "conversation with this turn; evalkit sends no further user turn.",
    )

    @model_validator(mode="after")
    def _completed_carries_answer_or_output(self) -> "RunStatus":
        if self.status == "completed" and self.answer is None and self.output is None:
            raise ValueError("a completed run must carry an answer or an output")
        return self

    @model_validator(mode="after")
    def _awaiting_input_carries_pending_input(self) -> "RunStatus":
        if self.status == "awaiting_input" and self.pending_input is None:
            raise ValueError("a run that is awaiting_input must carry pending_input")
        if self.status != "awaiting_input" and self.pending_input is not None:
            raise ValueError("only a run that is awaiting_input may carry pending_input")
        return self


class RunListParams(BaseModel):
    query: str | None = Field(
        default=None,
        description="Free-text filter over runs. Text that looks like an id (8 or more "
        "hex characters; dashes and case ignored) matches runs whose id starts with it. "
        "Any other text matches runs whose title contains it, case-insensitive.",
    )
    user_id: str | None = Field(default=None, description="Filter to one user's runs.")
    org_id: str | None = Field(default=None, description="Filter to one org's runs.")
    limit: int = Field(default=50, description="Page size.")
    offset: int = Field(default=0, description="Page start.")
    since: datetime | None = Field(
        default=None, description="Only runs created at or after this time (ISO 8601)."
    )
    until: datetime | None = Field(
        default=None, description="Only runs created before this time (ISO 8601)."
    )

    def as_query(self) -> dict[str, str | int]:
        return {
            k: v.isoformat().replace("+00:00", "Z") if isinstance(v, datetime) else v
            for k, v in self.model_dump().items()
            if v is not None
        }


class RunListItem(HarnessModel):
    run_id: str = Field(description="Usable with the other /runs/{id} endpoints.")
    title: str | None = Field(default=None, description="Display title for the run/session.")
    user_id: str | None = Field(
        default=None, description="Optional filter value; fixed dummy if no multi-tenancy."
    )
    org_id: str | None = Field(
        default=None, description="Optional filter value; fixed dummy if no multi-tenancy."
    )
    created_at: datetime | None = Field(
        default=None,
        description="When this run was created, which the listing is ordered by. For a harness "
        "with several runs per session, the run's own time, never the session's: evalkit finds "
        "a session's newer runs by it.",
    )
    session_started_at: datetime | None = Field(
        default=None,
        description="When the run's session started, for a harness that keeps several of its own "
        "runs per session. Without it evalkit takes `created_at`.",
    )
    session_id: str | None = Field(
        default=None,
        description="The session this run belongs to, for a harness that keeps several of its "
        "own runs per session (for example one per chat message) and answers each of them with "
        "the whole session. evalkit's run is the session: items sharing a session_id are listed "
        "once, as the newest of them.",
    )


class RunList(HarnessModel):
    runs: list[RunListItem] = Field(description="Page of runs, newest first.")
    total: int = Field(description="Total runs matching the query.")


class FileEntry(HarnessModel):
    path: str = Field(description="Workspace-relative path.")
    size: int = Field(description="Size in bytes.")
    content_type: str | None = Field(default=None, description="MIME type, if known.")


class FileList(HarnessModel):
    files: list[FileEntry] = Field(description="Workspace listing.")
