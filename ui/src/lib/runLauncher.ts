import { hasAnyTag } from "./tags";
import type { CaseView, JudgeSettings } from "./types";

export type Scope = "all" | "tags" | "file" | "cases";

export interface ScopeChoice {
  scope: Scope;
  tags: string[];
  file: string;
  caseIds: string[];
}

export type Selection =
  { all: true } | { tags: string[] } | { case_ids: string[] };

export interface LaunchRequest {
  dataset: string;
  agent: string;
  repetitions: number;
  selection: Selection;
  model: string | null;
  judge: JudgeSettings | null;
  evaluation_concurrency: number | null;
}

export function sourceFiles(
  examples: CaseView[],
): { name: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const ex of examples) {
    const source = ex.source;
    if (source) counts.set(source, (counts.get(source) ?? 0) + 1);
  }
  return [...counts]
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

export function casesInScope(
  examples: CaseView[],
  choice: ScopeChoice,
): CaseView[] {
  switch (choice.scope) {
    case "all":
      return examples;
    case "tags":
      return examples.filter((ex) => hasAnyTag(ex.split_tags, choice.tags));
    case "file":
      return examples.filter((ex) => ex.source === choice.file);
    case "cases": {
      const wanted = new Set(choice.caseIds);
      return examples.filter((ex) => wanted.has(ex.case_id));
    }
  }
}

export function selectionFor(
  examples: CaseView[],
  choice: ScopeChoice,
): Selection | null {
  if (choice.scope === "all") return { all: true };
  if (choice.scope === "tags")
    return choice.tags.length ? { tags: choice.tags } : null;
  const ids = casesInScope(examples, choice).map((ex) => ex.case_id);
  return ids.length ? { case_ids: ids } : null;
}

const quote = (value: string) =>
  /^[\w./:@=+-]+$/.test(value) ? value : `'${value.replaceAll("'", "'\\''")}'`;

export function cliCommand(req: LaunchRequest): string {
  const parts = [
    "evalkit run",
    quote(req.dataset),
    `--agent ${quote(req.agent)}`,
  ];
  if (req.repetitions !== 1) parts.push(`--runs ${req.repetitions}`);
  if ("tags" in req.selection)
    parts.push(...req.selection.tags.map((tag) => `--tag ${quote(tag)}`));
  if ("case_ids" in req.selection)
    parts.push(...req.selection.case_ids.map((id) => `--case-id ${quote(id)}`));
  if (req.model) parts.push(`--model ${quote(req.model)}`);
  if (req.judge) {
    parts.push(
      `--judge-model ${quote(req.judge.model)}`,
      req.judge.provider
        ? `--judge-provider ${quote(req.judge.provider)}`
        : `--judge-base-url ${quote(req.judge.base_url ?? "")}`,
    );
    if (req.judge.reasoning_effort)
      parts.push(`--judge-effort ${quote(req.judge.reasoning_effort)}`);
  }
  if (req.evaluation_concurrency)
    parts.push(`--evaluation-concurrency ${req.evaluation_concurrency}`);
  return parts.join(" ");
}
