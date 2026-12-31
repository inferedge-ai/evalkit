import type { BadgeVariant } from "@/components/ui/badge";
import type {
  AgentInfo,
  Experiment,
  ExperimentState,
  Progress,
  Report,
} from "./types";

export const STATUSES: ExperimentState[] = [
  "completed",
  "running",
  "evaluating",
  "failed",
];

export const ACTIVE: ExperimentState[] = ["running", "evaluating"];

export function isActive(status: ExperimentState): boolean {
  return ACTIVE.includes(status);
}

export const STATUS_TONE: Record<string, BadgeVariant> = {
  completed: "pass",
  running: "info",
  evaluating: "info",
  failed: "fail",
};

export const RUN_STATUS_TONE: Record<string, BadgeVariant> = {
  completed: "pass",
  queued: "info",
  running: "info",
  failed: "fail",
  timeout: "fail",
  cancelled: "secondary",
};

export function progressLabel(progress: Progress): string {
  const { total, ran, evaluated } = progress;
  return [
    `${ran}/${total} ran`,
    `${evaluated}/${total} evaluated`,
    ...erroredParts(progress, "errored", "partly errored"),
    ...invalidParts(progress, false),
  ].join(" · ");
}

function erroredParts(
  progress: Progress,
  errored: string,
  partly: string,
): string[] {
  return [
    ...(progress.errored ? [`${progress.errored} ${errored}`] : []),
    ...(progress.partly_errored
      ? [`${progress.partly_errored} ${partly}`]
      : []),
  ];
}

function invalidParts(progress: Progress, short: boolean): string[] {
  const count = progress.invalid_runs;
  if (!count) return [];
  if (short) return [`${count} invalid`];
  return [`${count} ${count === 1 ? "run" : "runs"} invalid`];
}

export function shortProgress(progress: Progress): string {
  return [
    `${progress.evaluated}/${progress.total}`,
    ...erroredParts(progress, "err", "part err"),
    ...invalidParts(progress, true),
  ].join(" · ");
}

export function selectedCases(report: Report): number {
  return Math.max(report.selected_cases, report.cases.length);
}

export function erroredNote(report: Report): string | null {
  const total = selectedCases(report);
  const notes = [];
  if (report.errored_cases)
    notes.push(
      `${report.errored_cases} of ${total} cases errored: no run completed with an answer, so they are left out of every score.`,
    );
  if (report.partly_errored_cases)
    notes.push(
      `${report.partly_errored_cases} of ${total} cases partly errored: scored only on the runs that completed.`,
    );
  if (report.invalid_runs)
    notes.push(
      `${report.invalid_runs} of ${report.total_runs} runs invalid: evalkit's judge failed playing the user or checking a turn, so they are not scored or counted against the agent. Resume the experiment to run them again.`,
    );
  if (report.flagged_runs)
    notes.push(
      `${report.flagged_runs} ${report.flagged_runs === 1 ? "conversation" : "conversations"} flagged: the simulated user broke its scenario; their scores are kept, and pass^k leaves them out.`,
    );
  if (report.ungrounded_runs)
    notes.push(
      `${report.ungrounded_runs} ${report.ungrounded_runs === 1 ? "conversation" : "conversations"} gave a figure or link that what the agent was given contradicts or never mentions; see claim_grounding. Their scores are kept.`,
    );
  if (report.partly_checked_runs)
    notes.push(
      `${report.partly_checked_runs} ${report.partly_checked_runs === 1 ? "conversation" : "conversations"} had figures or links that were not all checked: claim_grounding covers the checked part only, and its explanation lists the rest.`,
    );
  if (report.not_tested_runs)
    notes.push(
      `${report.not_tested_runs} ${report.not_tested_runs === 1 ? "conversation" : "conversations"} not tested: what the case tests never came up, so they neither passed nor failed.`,
    );
  return notes.length ? notes.join(" ") : null;
}

export function isIncomplete(progress: Progress): boolean {
  return progress.evaluated < progress.total;
}

export const EXPERIMENT_LIST_LIMIT = 200;

export function listCapNote(count: number): string | null {
  return count >= EXPERIMENT_LIST_LIMIT
    ? `Showing the latest ${EXPERIMENT_LIST_LIMIT} experiments; older ones are not listed.`
    : null;
}

type Resumable = Pick<Experiment, "status"> & {
  resumable: boolean;
  pending_runs: boolean;
};

export function canResume(exp: Resumable): boolean {
  return exp.resumable;
}

export function reevaluateStrandsCases(exp: Resumable): boolean {
  return exp.status === "failed" && exp.pending_runs;
}

export function resumeHint(
  exp: Pick<Experiment, "id" | "dataset" | "agent">,
  driver: AgentInfo["driver"],
): string {
  if (driver === "sdk")
    return `re-run from your script: run_experiment(..., resume=${exp.id})`;
  return `evalkit run ${exp.dataset} --agent ${exp.agent} --resume ${exp.id}`;
}
