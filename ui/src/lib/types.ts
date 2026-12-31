// ── Auth ─────────────────────────────────────────────────────────────────
export interface Me {
  username: string;
  is_admin: boolean;
  email: string | null;
  kind: "human" | "machine";
  personal_workspace: string | null;
  // workspace name → the roles this user holds there (writer, reviewer).
  roles: Record<string, WorkspaceRole[]>;
}

export type WorkspaceRole = "writer" | "reviewer";

// ── Workspaces (mirrors api/workspaces.py) ───────────────────────────────
export interface WorkspaceInfo {
  id: number;
  name: string;
  type: "personal" | "shared";
  archived: boolean;
  promotes_to: string | null;
  promoted_from: string | null;
  members: number;
}

export interface MemberRow {
  username: string;
  role: WorkspaceRole;
  granted_by: string;
  created_at: string;
}

export interface TracingTokenInfo {
  id: number;
  workspace: string;
  name: string;
  description: string | null;
  prefix: string;
  created_by: string;
  created_at: string;
  last_used_at: string | null;
}

export interface CreatedTracingToken extends TracingTokenInfo {
  token: string;
}

export interface UserRow {
  id: number;
  username: string;
  is_admin: boolean;
  archived: boolean;
  created_at: string;
}

// ── Settings (mirrors contracts/settings.py) ─────────────────────────────
// Exactly one of provider (scored on the server) or base_url (bring your own key).
export interface JudgeSettings {
  provider?: string | null;
  base_url?: string | null;
  api_type?: string | null;
  model: string;
  reasoning_effort?: string | null;
  max_tokens?: number | null;
  params?: Record<string, unknown>;
}

export interface AgentSettings {
  max_concurrent_runs: number;
  trajectory_wait_seconds: number;
  run_timeout_seconds: number;
  conversation_timeout_seconds: number;
  poll_interval_seconds: number;
  stop_grace_seconds: number;
  provides: Record<string, boolean | string[]> | null;
  trace_source: string | null;
  project: string | null;
  trace_filter: string | null;
  import_settle_seconds: number;
  import_wait_seconds: number;
  // A cron expression of five fields, in UTC.
  app_runs_cron: string;
  app_runs_per_pass: number;
}

export interface RemoteEvaluatorInfo {
  name: string;
  workspace: string;
  ref: string;
  kind: "score" | "gauge";
  settings: { endpoint: string; timeout_seconds: number };
  archived: boolean;
  has_api_key: boolean;
}

export interface LlmProviderInfo {
  name: string;
  base_url: string | null;
  api_type: string;
  has_api_key: boolean;
  archived: boolean;
  managed: boolean;
}

export interface TraceSourceInfo {
  id: number;
  name: string;
  provider: "phoenix" | "langfuse";
  url: string;
  archived: boolean;
}

// ── Datasets (mirrors store/base.py DatasetRow, CaseView) ──────────────
export interface DatasetSync {
  id: number;
  source: "git" | "promotion" | "extension";
  detail: {
    sha?: string;
    branch?: string;
    dirty?: boolean;
    actor?: string;
    row_count?: number;
    counts?: Record<string, number>;
  } & Record<string, unknown>;
  actor: string;
  created_at: string;
}

// The frontmatter of the dataset folder's README.md.
export type DatasetMetadata = {
  description?: string;
  attribution?: string;
  license?: { name: string; url?: string | null };
  links?: { label: string; url: string }[];
} & Record<string, unknown>;

export interface Dataset {
  id: number;
  workspace: string;
  workspace_is_shared: boolean;
  name: string;
  kind: "suite";
  metadata: DatasetMetadata;
  // The README.md body; only on GET /api/datasets/{ref}.
  readme?: string | null;
  last_sync: DatasetSync | null;
  // name@workspace, the reference every API path takes.
  ref: string;
}

export interface CaseFile {
  key: string;
  sha256: string;
  context: string;
}

// ── Conversation cases (mirrors contracts/conversation.py) ──────────────
export type UserMode = "scripted" | "golden" | "simulated" | "hybrid";

export interface ConversationSpec {
  user: {
    mode: UserMode;
    turns?: string[];
    persona?: string | null;
    goal?: string | null;
    known?: Record<string, string>;
    unknown?: string[];
    constraints?: string[];
    difficulty?: string;
  };
  history?: { role: "user" | "assistant"; content: string }[];
  max_turns?: number | null;
  success_condition?: string | null;
  stop_on_stuck?: boolean;
  // Keyed by the number of the user message; 1 is input.question.
  expect?: Record<string, string>;
}

// Mirrors the parts of core/conversation/record.py the run page shows.
export interface ConversationRecord {
  turns: number;
  max_turns: number;
  ended_by: string;
  reason?: string | null;
  mode: UserMode;
  user_messages: string[];
  truncated?: boolean;
}

export interface CaseView {
  case_ref: number;
  case_id: string;
  content_hash: string;
  input: Record<string, unknown>;
  expected: Record<string, unknown> | null;
  evaluators: Record<string, unknown>;
  effective_evaluators: Record<string, unknown>;
  tags: string[];
  split_tags: string[];
  source: string | null;
  files: CaseFile[];
  review_state: string | null;
  review?: ReviewSummary | null;
  twin?: TwinStatus | null;
  conversation?: ConversationSpec | null;
}

export interface TwinStatus {
  workspace: string;
  state: "absent" | "same" | "differs";
  content_hash: string | null;
  review: ReviewSummary | null;
  overlays_differ: boolean;
  href: string;
}

export interface TagInfo {
  name: string;
  count: number;
}

// ── Experiments (mirrors store/base.py Experiment) ───────────────────────
export type ExperimentState = "running" | "evaluating" | "completed" | "failed";

export interface GitRevision {
  sha?: string | null;
  branch?: string | null;
  dirty?: boolean | null;
}

export interface ExperimentConfig {
  model: string | null;
  judge: JudgeSettings;
  selection: {
    all?: boolean;
    tags?: string[] | null;
    case_ids?: string[] | null;
  };
  revision: GitRevision | null;
  snapshot: {
    capabilities: Record<string, unknown>;
    trajectory_source: "atif" | "otel";
    trajectory_wait_seconds: number;
    remote_evaluators: Record<
      string,
      { endpoint: string; timeout_seconds: number }
    >;
    code_evaluators: string[];
    evalkit_version: string | null;
  };
}

export interface Progress {
  total: number;
  ran: number;
  evaluated: number;
  errored?: number;
  partly_errored?: number;
  invalid_runs?: number;
}

export interface Experiment {
  id: number;
  number: number;
  workspace: string;
  dataset: string;
  agent: string;
  agent_id: number;
  created_by: string;
  status: ExperimentState;
  status_error: string | null;
  lease_holder: string | null;
  lease_expires_at: string | null;
  repetitions: number;
  config: ExperimentConfig;
  started_at: string;
  ended_at: string | null;
}

export interface ExperimentListItem extends Experiment {
  progress: Progress;
  // Bucket name → mean, by the scorecard's bucket rules.
  scores: Record<string, number | null>;
  cost_usd: number | null;
  avg_latency_ms: number | null;
}

export type CaseRunState = "pending" | "ran" | "evaluated";

export interface ExperimentInfo extends Experiment {
  progress: Progress;
  case_states: Record<string, CaseRunState>;
  can_change: boolean;
  server_may_drive: boolean;
  resumable: boolean;
  pending_runs: boolean;
}

// One experiment's bucket scores for a single case (score-history views).
export interface CaseScorePoint {
  experiment_id: number;
  number: number;
  agent: string;
  model: string | null;
  created_by: string;
  created_at: string;
  repetitions: number;
  // Keyed by bucket name (content, trajectory, presentation, efficiency,
  // custom); see bucketColumns.ts for which are shown.
  scores: Record<string, number | null>;
  cost_usd: number | null;
}

export interface CaseScoresResponse {
  case_id: string;
  points: CaseScorePoint[];
}

// ── Server meta (/api/meta) ──────────────────────────────────────────────
export interface Meta {
  // Shared agents, as full refs (name@workspace).
  agents: string[];
  // agent ref (name@workspace) → repo base URL, e.g. https://github.com/inferedge-ai/evalkit
  agent_repos: Record<string, string>;
  // otel.settle_seconds: how long a session must be quiet before it is settled.
  settle_seconds?: number;
  // Names of the trace sources configured for history import.
  trace_sources?: string[];
}

// ── Scorecard (mirrors core/scorecard.py Report) ─────────────────────────
export interface CaseRow {
  case_id: string;
  scores: Record<string, number | null>;
  explanations: Record<string, string | null>;
  gauges: Record<string, number | null>;
  errors: Record<string, string>;
  run_errors: string[];
  errored_runs: number;
  invalid_runs?: number;
  flagged_runs?: number;
  ungrounded_runs?: number;
  partly_checked_runs?: number;
  not_tested_runs?: number;
  repetitions: number;
  overall: number | null;
  baseline_overall: number | null;
  delta: number | null;
}

export interface EvaluatorStat {
  name: string;
  score: number | null;
  cases: number;
  errors: number;
  bucket: string | null;
  source: string;
}

export interface GaugeStat {
  name: string;
  mean: number | null;
  median: number | null;
  count: number;
}

export interface Interval {
  low: number;
  high: number;
}

export interface PassK {
  k: number;
  value: number;
  cases: number;
}

export interface Reliability {
  runs: number;
  cases: number;
  skipped_cases: number;
  min_runs: number;
  max_runs: number;
  pass_k: PassK[];
  pass_1: number;
  pass_1_ci: Interval;
  pass_all: number;
  pass_all_ci: Interval;
  confidence: number;
  mean_spread: number | null;
}

export interface Report {
  experiment_id: string;
  name: string;
  dataset: string;
  metadata: Record<string, unknown>;
  cases: CaseRow[];
  evaluators: EvaluatorStat[];
  buckets: Record<string, number | null>;
  bucket_cases: Record<string, number>;
  selected_cases: number;
  errored_cases: number;
  partly_errored_cases: number;
  invalid_runs: number;
  total_runs: number;
  flagged_runs: number;
  ungrounded_runs?: number;
  partly_checked_runs?: number;
  not_tested_runs?: number;
  gauges: GaugeStat[];
  evaluator_columns: string[];
  baseline_id: string | null;
  reliability?: Reliability | null;
}

// ── Evaluation rows on a run (mirrors store/base.py EvaluationRow) ──────
export interface EvaluationRow {
  producer: string;
  name: string;
  kind: "score" | "gauge";
  source: "builtin" | "remote" | "code" | "extension";
  scored_on: "local" | "server";
  value: number | null;
  label: string | null;
  explanation: string | null;
  error: string | null;
}

// The card renderer's shape (detail parsed out of the explanation JSON).
export interface EvalScore {
  score: number | null;
  label: string | null;
  explanation: string | null;
  detail?: Record<string, unknown>;
  items?: Record<string, unknown>[];
  summary?: Record<string, number>;
  scored_on?: "local" | "server";
}

// ── Agents / Harness API proxies ─────────────────────────────────────────
export interface AgentInfo {
  id: number;
  name: string;
  workspace: string;
  // name@workspace, the reference every API path takes.
  ref: string;
  // Same as ref: slugs are always name@workspace.
  slug: string;
  workspace_type: "personal" | "shared";
  harness_url: string | null;
  // "otel" when trajectories come from collected spans, else "atif".
  trajectory_source: "atif" | "otel";
  repo_url: string | null;
  settings: AgentSettings;
  // Who drives the agent: the server, its owner's CLI, or the SDK.
  driver: "server" | "cli" | "sdk";
  archived: boolean;
  // A key is stored on the server (shared agents only); its value is never returned.
  has_api_key: boolean;
  // Up to when the server has stored this agent's app runs.
  app_runs_stored_until: string | null;
}

// ── Traces (mirrors db/mappings.py and core/traces/sessions.py) ──────────
export interface MappingPreset {
  name: string;
  document: Record<string, unknown>;
}

export interface MappingRecord {
  id: number;
  version: number;
  status: "draft" | "active" | "retired";
  document: Record<string, unknown>;
  created_by: string | null;
  created_at: string;
  activated_at: string | null;
}

export interface EsfMessage {
  role: string;
  text?: string | null;
  reasoning?: string | null;
  tool_calls?: { id: string; name: string }[] | null;
  tool_call_id?: string | null;
}

export interface EsfSpan {
  span_id: string;
  trace_id: string;
  parent_id: string | null;
  name: string;
  kind: "llm" | "tool" | "agent" | "chain" | "retriever" | "other";
  started_at: string;
  ended_at: string | null;
  error: string | null;
  model?: string | null;
  input_messages?: EsfMessage[] | null;
  output_messages?: EsfMessage[] | null;
  tool_name?: string | null;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  cached_tokens?: number | null;
  cache_write_tokens?: number | null;
  unmapped: string[];
}

export interface SessionTrajectory {
  settled: boolean;
  root_present: boolean;
  span_count: number;
  mapping_version: number | null;
  unmapped_attributes: string[];
  trajectory: AtifTrajectory | null;
  esf?: EsfSpan[] | null;
}

export interface RunListItem {
  run_id: string;
  title: string | null;
  user_id: string | null;
  org_id?: string | null;
  created_at: string | null;
  status?: string | null;
  duration_ms?: number | null;
  experiment_id?: number | null;
  experiment_number?: number | null;
  case_id?: string | null;
  stored?: boolean;
}

export interface RunList {
  runs: RunListItem[];
  total: number;
  harness_note?: string;
}

export interface FileEntry {
  path: string;
  size: number;
  content_type: string | null;
}

export interface HarnessCheckReport {
  agent: string;
  checks: Record<
    string,
    { status: "pass" | "warn" | "fail" | "skipped"; detail: string }
  >;
}

// ── ATIF trajectory (mirrors contracts/atif.py) ──────────────────────────
export interface AtifContentPart {
  type: string;
  text?: string;
  media_type?: string;
  path?: string;
}

export interface AtifToolCall {
  tool_call_id: string;
  function_name: string;
  arguments: Record<string, unknown>;
  extra?: Record<string, unknown> | null;
}

export interface AtifSubagentRef {
  trajectory_id?: string | null;
  trajectory_path?: string | null;
  session_id?: string | null;
}

export interface AtifObservationResult {
  source_call_id?: string | null;
  content?: string | AtifContentPart[] | null;
  subagent_trajectory_ref?: AtifSubagentRef[] | null;
  extra?: Record<string, unknown> | null;
}

export interface AtifStepMetrics {
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  cached_tokens?: number | null;
  cost_usd?: number | null;
  extra?: Record<string, unknown> | null;
}

export interface AtifStep {
  step_id: number;
  timestamp?: string | null;
  source: "user" | "agent" | "system";
  message?: string | AtifContentPart[] | null;
  reasoning_content?: string | null;
  tool_calls?: AtifToolCall[] | null;
  observation?: { results: AtifObservationResult[] } | null;
  metrics?: AtifStepMetrics | null;
  model_name?: string | null;
}

export interface AtifTrajectory {
  schema_version: string;
  session_id?: string | null;
  trajectory_id?: string | null;
  agent?: {
    name: string;
    version?: string | null;
    model_name?: string | null;
  } | null;
  steps: AtifStep[];
  final_metrics?: {
    total_prompt_tokens?: number | null;
    total_completion_tokens?: number | null;
    total_cached_tokens?: number | null;
    total_cost_usd?: number | null;
    total_steps?: number | null;
  } | null;
  subagent_trajectories?: AtifTrajectory[] | null;
  extra?: Record<string, unknown> | null;
}

// ── Run detail (mirrors store/base.py RunDetail) ─────────────────────────
export interface AgentRunRecord {
  harness_run_id: string;
  status: string;
  answer: string | null;
  output: Record<string, unknown> | null;
  error: string | null;
  started_at: string;
  ended_at: string | null;
  trajectory_key: string | null;
  trajectory_status: string | null;
  trajectory_note?: string | null;
  metrics: Record<string, unknown>;
  title: string | null;
}

export interface RunDetail {
  experiment_run_id: number;
  case_id: string;
  repetition: number;
  agent_run_id: number;
  agent_run: AgentRunRecord;
  evaluations: EvaluationRow[];
  invalid_reason?: string | null;
  conversation?: ConversationRecord | null;
}

// ── Imports ──────────────────────────────────────────────────────────────
export interface LintFinding {
  severity: string;
  code: string;
  case_id: string;
  message: string;
}

// ── Review ───────────────────────────────────────────────────────────────
export type ReviewState =
  "unreviewed" | "review_requested" | "changes_requested" | "approved";

export interface ReviewSummary {
  state: ReviewState;
  requested_to: string | null;
  updated_at: string | null;
}

export interface CaseEvent {
  id: number;
  dataset: string;
  case_id: string;
  content_hash: string;
  kind: "synced" | "review_requested" | "approved" | "changes_requested";
  actor: string;
  target: string | null;
  created_at: string;
}

export interface CaseComment {
  id: number;
  dataset: string;
  case_id: string;
  content_hash: string;
  parent_id: number | null;
  author: string;
  body: string;
  resolved: boolean;
  created_at: string;
}

export interface CommentThread extends CaseComment {
  replies: CaseComment[];
}

export interface QueueItem {
  dataset: string;
  case_id: string;
  requested_to: string | null;
  requested_by: string;
  author: string | null;
  requested_at: string | null;
  input: string;
}

export type CliInfo = {
  version: string;
  package: string;
};
