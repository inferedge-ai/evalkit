import { Card, CardContent } from "@/components/ui/card";
import { PLAYED_BY } from "../lib/conversation";
import type { ConversationSpec } from "../lib/types";
import {
  Detail,
  ExpectedReply,
  FixedHistory,
  Message,
  ScenarioDetails,
} from "./ConversationView";

function HowItRuns({ spec }: { spec: ConversationSpec }) {
  const { user } = spec;
  const simulated = user.mode === "simulated" || user.mode === "hybrid";
  return (
    <Card>
      <CardContent>
        <dl className="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-[max-content_minmax(0,1fr)] sm:gap-y-2">
          <Detail label="User">{PLAYED_BY[user.mode]}</Detail>
          {spec.max_turns && (
            <Detail label="Turn limit">{spec.max_turns}</Detail>
          )}
          {simulated && <ScenarioDetails spec={spec} />}
          {spec.stop_on_stuck && (
            <Detail label="Stops early">
              When the agent fails the message it was just given
            </Detail>
          )}
        </dl>
      </CardContent>
    </Card>
  );
}

export function CaseConversation({
  opening,
  spec,
}: {
  opening: string;
  spec: ConversationSpec;
}) {
  const { mode, turns = [] } = spec.user;
  const simulated = mode === "simulated" || mode === "hybrid";
  return (
    <>
      <div className="eyebrow">Conversation</div>
      <HowItRuns spec={spec} />
      <div className="eyebrow">Messages in the case</div>
      <FixedHistory messages={spec.history ?? []} />
      <ol className="flex flex-col gap-3">
        {[opening, ...turns].map((text, index) => (
          <li key={index} aria-label={`Message ${index + 1}`}>
            <Card>
              <CardContent className="flex flex-col gap-4">
                <span className="text-meta font-medium">Turn {index + 1}</span>
                <Message role="user" text={text} />
                <ExpectedReply text={spec.expect?.[index + 1]} />
              </CardContent>
            </Card>
          </li>
        ))}
      </ol>
      {simulated && (
        <p className="mt-3 text-sm text-muted-foreground">
          The simulated user writes every message after{" "}
          {turns.length > 0 ? "these" : "this one"}, during the run.
        </p>
      )}
    </>
  );
}
