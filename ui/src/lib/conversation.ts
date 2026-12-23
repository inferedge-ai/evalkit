import type { ConversationRecord, ConversationSpec } from "./types";

type Message = ConversationRecord["messages"][number];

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

export function conversationTurns(
  record: ConversationRecord,
  spec?: ConversationSpec | null,
): { history: Message[]; turns: ConversationTurn[]; authorsKnown: boolean } {
  const start = record.history_len ?? 0;
  const scripted = scriptedMessages(record.mode, spec);
  const turns = record.messages
    .slice(start)
    .reduce<ConversationTurn[]>((all, message) => {
      const last = all.at(-1);
      if (message.role === "assistant" && last)
        return [
          ...all.slice(0, -1),
          { ...last, replies: [...last.replies, message.content] },
        ];
      if (message.role === "assistant") return all;
      const number = all.length + 1;
      const byCase = scripted !== null && number <= scripted;
      return [...all, { number, user: message.content, replies: [], byCase }];
    }, []);
  return {
    history: record.messages.slice(0, start),
    turns,
    authorsKnown: scripted !== null,
  };
}
