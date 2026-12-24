import { messageText } from "./atif";
import type {
  AtifStep,
  AtifTrajectory,
  ConversationRecord,
  ConversationSpec,
} from "./types";

export interface ConversationTurn {
  number: number;
  user: string;
  replies: string[];
  byCase: boolean;
}

export const PLAYED_BY: Record<ConversationRecord["mode"], string> = {
  scripted: "Scripted user",
  golden: "Fixed history",
  simulated: "Simulated user",
  hybrid: "Scripted, then simulated user",
};

const ENDED: Record<string, string> = {
  user_done: "the simulated user was done",
  script_end: "every scripted message was sent",
  transfer: "the agent handed the user to someone else",
  out_of_scope: "the agent said it cannot help with this",
  max_turns: "the turn limit was reached",
  agent_ended: "the agent ended it",
  timeout: "the run timed out",
  error: "the agent failed",
  cancelled: "the run was cancelled",
  simulator_error: "the simulated user failed",
  goal_met: "the success condition was met",
  agent_stuck: "the agent failed the user's message",
  stop_judge_error: "the judge that checks each turn failed",
};

export function endedText(endedBy: string): string {
  return ENDED[endedBy] ?? endedBy.replaceAll("_", " ");
}

function scriptedMessages(
  mode: ConversationRecord["mode"],
  spec?: ConversationSpec | null,
): number | null {
  if (mode === "scripted" || mode === "golden") return Infinity;
  if (mode === "simulated") return 1;
  return spec ? 1 + (spec.user.turns ?? []).length : null;
}

function stepsPerTurn(
  trajectory: AtifTrajectory,
  count: number,
): AtifStep[][] | null {
  const extra = trajectory.extra ?? {};
  const unassigned = Array.isArray(extra.conversation_unassigned_step_ids)
    ? extra.conversation_unassigned_step_ids
    : [];
  const steps = trajectory.steps.filter((s) => !unassigned.includes(s.step_id));
  const boundaries = Array.isArray(extra.conversation_turns)
    ? extra.conversation_turns.map((turn) => turn?.first_step_id)
    : [];
  const stored =
    boundaries.length > 0 &&
    boundaries.length <= count &&
    boundaries.every(
      (first, i) =>
        typeof first === "number" && (i === 0 || first > boundaries[i - 1]),
    );
  const firsts: number[] = stored
    ? boundaries
    : steps.filter((s) => s.source === "user").map((s) => s.step_id);
  if (!stored && firsts.length !== count) return null;
  // A last message the agent never took has no boundary.
  return Array.from({ length: count }, (_, i) =>
    steps.filter(
      (s) =>
        s.step_id >= (firsts[i] ?? Infinity) &&
        s.step_id < (firsts[i + 1] ?? Infinity),
    ),
  );
}

function replies(steps: AtifStep[]): string[] {
  return steps
    .filter((step) => step.source === "agent")
    .map((step) => messageText(step.message))
    .filter((text) => text.trim() !== "");
}

export function conversationTurns(
  record: ConversationRecord,
  trajectory: AtifTrajectory | null,
  spec?: ConversationSpec | null,
): {
  turns: ConversationTurn[];
  authorsKnown: boolean;
  repliesPlaced: boolean;
} {
  const scripted = scriptedMessages(record.mode, spec);
  const steps =
    trajectory && stepsPerTurn(trajectory, record.user_messages.length);
  return {
    turns: record.user_messages.map((user, i) => ({
      number: i + 1,
      user,
      replies: steps ? replies(steps[i]) : [],
      byCase: scripted !== null && i < scripted,
    })),
    authorsKnown: scripted !== null,
    repliesPlaced: steps !== null,
  };
}
