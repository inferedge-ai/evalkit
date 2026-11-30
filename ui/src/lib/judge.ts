import type { JudgeSettings } from "./types";

export interface JudgeChoice {
  model: string;
  provider: string;
  reasoning_effort: string;
}

export function judgeChoice(defaults: JudgeSettings): JudgeChoice {
  return {
    model: defaults.model,
    provider: defaults.provider ?? "",
    reasoning_effort: defaults.reasoning_effort ?? "",
  };
}

// The judge a launch sends: null keeps the server default, so an experiment
// records an override only when the user changed something.
export function judgeOverride(
  defaults: JudgeSettings | null,
  choice: JudgeChoice,
): JudgeSettings | null {
  if (!defaults) {
    const provider = choice.provider.trim();
    const model = choice.model.trim();
    if (!provider || !model) return null;
    const effort = choice.reasoning_effort.trim();
    return effort
      ? { provider, model, reasoning_effort: effort }
      : { provider, model };
  }
  const picked = {
    model: choice.model.trim() || defaults.model,
    provider: choice.provider.trim() || defaults.provider || "",
    reasoning_effort:
      choice.reasoning_effort.trim() || defaults.reasoning_effort || null,
  };
  const same =
    picked.model === defaults.model &&
    picked.provider === defaults.provider &&
    picked.reasoning_effort === (defaults.reasoning_effort || null);
  return same ? null : { ...defaults, ...picked, base_url: null };
}

export interface ParamRow {
  key: string;
  value: string;
}

export function paramRows(params: Record<string, unknown> | undefined) {
  return Object.entries(params ?? {}).map(([key, value]) => ({
    key,
    value: typeof value === "string" ? value : JSON.stringify(value),
  }));
}

// A value is read as JSON when it parses (0, true, 0.2), otherwise as text,
// as `evalkit judge-default set --param` reads it.
export function paramsOf(rows: ParamRow[]): Record<string, unknown> {
  const params: Record<string, unknown> = {};
  for (const { key, value } of rows) {
    if (!key.trim()) continue;
    try {
      params[key.trim()] = JSON.parse(value);
    } catch {
      params[key.trim()] = value;
    }
  }
  return params;
}
