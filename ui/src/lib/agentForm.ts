import type { ApiKeyValue } from "./ApiKeyField";
import type { AgentInfo, AgentSettings } from "./types";

export interface AgentFormValues {
  workspace: string;
  name: string;
  harness_url: string;
  trajectory_source: "atif" | "otel";
  repo_url: string;
  mapping: string;
  api_key: ApiKeyValue;
  trace_source: string;
  project: string;
  trace_filter: string;
  app_runs_cron: string;
  // A datetime-local value, in the browser's time zone.
  app_runs_since: string;
  settings: Record<NumericSetting, string>;
}

type NumericSetting = keyof Omit<
  AgentSettings,
  "provides" | "trace_source" | "project" | "trace_filter" | "app_runs_cron"
>;

export const DEFAULT_APP_RUNS_CRON = "*/5 * * * *";
const DAY_MS = 24 * 60 * 60 * 1000;

export const RUNS_PER_PASS_FIELD: {
  key: keyof AgentFormValues["settings"];
  label: string;
  min: number;
  max: number;
} = { key: "app_runs_per_pass", label: "Runs per pass", min: 1, max: 1000 };

export function toLocalInput(moment: Date): string {
  const local = new Date(moment.getTime() - moment.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 16);
}

// The server stores the app runs of agents that send traces, and of shared
// agents it can reach through their harness.
export function storesAppRuns(
  values: AgentFormValues,
  shared: boolean,
): boolean {
  return (
    values.trajectory_source === "otel" ||
    (shared && values.harness_url.trim() !== "")
  );
}

export function listsHarnessRuns(
  values: AgentFormValues,
  shared: boolean,
): boolean {
  return storesAppRuns(values, shared) && values.trajectory_source === "atif";
}

export const SETTING_FIELDS: {
  key: keyof AgentFormValues["settings"];
  label: string;
  min: number;
}[] = [
  { key: "max_concurrent_runs", label: "Max concurrent runs", min: 1 },
  { key: "run_timeout_seconds", label: "Run timeout (s)", min: 0 },
  {
    key: "conversation_timeout_seconds",
    label: "Conversation timeout (s)",
    min: 1,
  },
  { key: "poll_interval_seconds", label: "Poll interval (s)", min: 0 },
  { key: "stop_grace_seconds", label: "Stop grace (s)", min: 0 },
  { key: "trajectory_wait_seconds", label: "Trajectory wait (s)", min: 0 },
];

export const IMPORT_FIELDS: {
  key: keyof AgentFormValues["settings"];
  label: string;
  min: number;
}[] = [
  { key: "import_settle_seconds", label: "Import settle (s)", min: 0 },
  { key: "import_wait_seconds", label: "Import wait (s)", min: 0 },
];

const DEFAULTS: AgentFormValues["settings"] = {
  max_concurrent_runs: "4",
  run_timeout_seconds: "840",
  conversation_timeout_seconds: "3600",
  poll_interval_seconds: "5",
  stop_grace_seconds: "120",
  trajectory_wait_seconds: "60",
  import_settle_seconds: "15",
  import_wait_seconds: "120",
  app_runs_per_pass: "100",
};

export function emptyAgentForm(workspace: string): AgentFormValues {
  return {
    workspace,
    name: "",
    harness_url: "",
    trajectory_source: "atif",
    repo_url: "",
    mapping: "",
    api_key: { key: "", clear: false },
    trace_source: "",
    project: "",
    trace_filter: "",
    app_runs_cron: DEFAULT_APP_RUNS_CRON,
    app_runs_since: toLocalInput(new Date(Date.now() - DAY_MS)),
    settings: { ...DEFAULTS },
  };
}

export function agentFormFrom(agent: AgentInfo): AgentFormValues {
  const settings = { ...DEFAULTS };
  for (const { key } of [
    ...SETTING_FIELDS,
    ...IMPORT_FIELDS,
    RUNS_PER_PASS_FIELD,
  ])
    settings[key] = String(agent.settings[key] ?? DEFAULTS[key]);
  return {
    workspace: agent.workspace,
    name: agent.name,
    harness_url: agent.harness_url ?? "",
    trajectory_source: agent.trajectory_source,
    repo_url: agent.repo_url ?? "",
    mapping: "",
    api_key: { key: "", clear: false },
    trace_source: agent.settings.trace_source ?? "",
    project: agent.settings.project ?? "",
    trace_filter: agent.settings.trace_filter ?? "",
    app_runs_cron: agent.settings.app_runs_cron ?? DEFAULT_APP_RUNS_CRON,
    app_runs_since: agent.app_runs_stored_until
      ? toLocalInput(new Date(agent.app_runs_stored_until))
      : "",
    settings,
  };
}

function parseMapping(text: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(text);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

export function agentFormErrors(
  values: AgentFormValues,
  mode: "create" | "edit",
  shared = false,
): string[] {
  const errors: string[] = [];
  if (mode === "create") {
    if (!values.name.trim()) errors.push("Name is required.");
    else if (values.name.includes("@")) errors.push("Name cannot contain @.");
    if (values.trajectory_source === "otel") {
      if (!values.mapping.trim())
        errors.push(
          "An agent whose trajectories come from traces needs a span mapping.",
        );
      else if (!parseMapping(values.mapping))
        errors.push("The span mapping is not a JSON object.");
    }
  } else if (
    values.trajectory_source === "otel" &&
    values.mapping.trim() &&
    !parseMapping(values.mapping)
  ) {
    errors.push("The span mapping is not a JSON object.");
  }
  const traced = values.trajectory_source === "otel" && values.trace_source;
  if (traced && !values.project.trim())
    errors.push("A trace source needs the agent's project in it.");
  const numeric = traced
    ? [...SETTING_FIELDS, ...IMPORT_FIELDS]
    : [...SETTING_FIELDS];
  if (listsHarnessRuns(values, shared)) {
    numeric.push(RUNS_PER_PASS_FIELD);
    const perPass = Number(values.settings[RUNS_PER_PASS_FIELD.key].trim());
    if (perPass > RUNS_PER_PASS_FIELD.max)
      errors.push(
        `${RUNS_PER_PASS_FIELD.label} must be at most ${RUNS_PER_PASS_FIELD.max}.`,
      );
  }
  if (storesAppRuns(values, shared)) {
    if (values.app_runs_cron.trim().split(/\s+/).length !== 5)
      errors.push(
        "The app runs schedule is a cron expression of five fields, such as */5 * * * *.",
      );
    if (
      values.app_runs_since &&
      Number.isNaN(new Date(values.app_runs_since).getTime())
    )
      errors.push("Store app runs since is not a date and time.");
    else if (
      values.app_runs_since &&
      new Date(values.app_runs_since).getTime() > Date.now()
    )
      errors.push("Store app runs since is in the future.");
  }
  for (const { key, label, min } of numeric) {
    const raw = values.settings[key].trim();
    const n = Number(raw);
    if (!raw || !Number.isInteger(n) || n < min)
      errors.push(`${label} must be a whole number of at least ${min}.`);
  }
  return errors;
}

function settingsOf(values: AgentFormValues): Omit<AgentSettings, "provides"> {
  const numbers = {} as Record<NumericSetting, number>;
  for (const { key } of [
    ...SETTING_FIELDS,
    ...IMPORT_FIELDS,
    RUNS_PER_PASS_FIELD,
  ])
    numbers[key] = Number(values.settings[key]);
  const source =
    values.trajectory_source === "otel" ? values.trace_source || null : null;
  return {
    ...numbers,
    app_runs_cron: values.app_runs_cron.trim(),
    trace_source: source,
    project: source ? values.project.trim() : null,
    trace_filter:
      source && values.trace_filter.trim() ? values.trace_filter.trim() : null,
  };
}

function appRunsSince(local: string): { app_runs_since?: string } {
  return local ? { app_runs_since: new Date(local).toISOString() } : {};
}

export function urlClearsKey(
  values: AgentFormValues,
  current: AgentInfo,
): boolean {
  return (
    current.has_api_key &&
    (values.harness_url.trim() || null) !== current.harness_url &&
    !values.api_key.key
  );
}

export function createAgentBody(
  values: AgentFormValues,
): Record<string, unknown> {
  const key = values.api_key.key ? { api_key: values.api_key.key } : {};
  return {
    ...key,
    workspace: values.workspace,
    name: values.name.trim(),
    harness_url: values.harness_url.trim() || null,
    trajectory_source: values.trajectory_source,
    repo_url: values.repo_url.trim() || null,
    settings: settingsOf(values),
    mapping:
      values.trajectory_source === "otel" ? parseMapping(values.mapping) : null,
    ...appRunsSince(values.app_runs_since),
  };
}

export function editAgentBody(
  values: AgentFormValues,
  current: AgentInfo,
): Record<string, unknown> {
  const body: Record<string, unknown> = {
    harness_url: values.harness_url.trim() || null,
    repo_url: values.repo_url.trim() || null,
    settings: { ...current.settings, ...settingsOf(values) },
  };
  if (values.trajectory_source !== current.trajectory_source)
    body.trajectory_source = values.trajectory_source;
  if (values.trajectory_source === "otel" && values.mapping.trim())
    body.mapping = parseMapping(values.mapping);
  if (values.api_key.key) body.api_key = values.api_key.key;
  else if (values.api_key.clear) body.api_key = null;
  if (values.app_runs_since !== agentFormFrom(current).app_runs_since)
    Object.assign(body, appRunsSince(values.app_runs_since));
  return body;
}
