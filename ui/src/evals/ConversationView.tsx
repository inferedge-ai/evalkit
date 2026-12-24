import { useState } from "react";
import type { ReactNode } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Markdown } from "@/components/widgets/Markdown";
import { cn } from "@/lib/utils";
import { conversationTurns, endedText, PLAYED_BY } from "../lib/conversation";
import type {
  AtifTrajectory,
  ConversationRecord,
  ConversationSpec,
} from "../lib/types";

const FOLD_ABOVE_CHARS = 2_000;

export function Message({
  role,
  text,
}: {
  role: "user" | "agent";
  text: string;
}) {
  const long = text.length > FOLD_ABOVE_CHARS;
  const [open, setOpen] = useState(false);
  const folded = long && !open;
  return (
    <div className="flex flex-col items-start gap-1.5">
      <Badge variant={role === "user" ? "secondary" : "outline"}>
        {role === "user" ? "User" : "Agent"}
      </Badge>
      <div
        className={cn(
          "w-full min-w-0",
          folded &&
            "max-h-96 overflow-hidden mask-b-from-70% focus-within:max-h-none focus-within:mask-none",
        )}
      >
        <Markdown text={text} math />
      </div>
      {long && (
        <Button
          variant="link"
          size="sm"
          className="px-0"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
        >
          {open ? "Show less" : "Show the whole message"}
        </Button>
      )}
    </div>
  );
}

export function Detail({
  label,
  children,
}: {
  label: string;
  children: ReactNode;
}) {
  return (
    <>
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 whitespace-pre-line">{children}</dd>
    </>
  );
}

export function ScenarioDetails({ spec }: { spec: ConversationSpec }) {
  const { user } = spec;
  const known = Object.entries(user.known ?? {});
  return (
    <>
      {user.persona && <Detail label="Persona">{user.persona}</Detail>}
      {user.goal && <Detail label="Goal">{user.goal}</Detail>}
      {known.length > 0 && (
        <Detail label="Knows">
          {known.map(([key, value]) => `${key}: ${value}`).join("\n")}
        </Detail>
      )}
      {(user.unknown ?? []).length > 0 && (
        <Detail label="Doesn't know">{user.unknown?.join("\n")}</Detail>
      )}
      {(user.constraints ?? []).length > 0 && (
        <Detail label="Constraints">{user.constraints?.join("\n")}</Detail>
      )}
      {user.difficulty && <Detail label="Difficulty">{user.difficulty}</Detail>}
      {spec.success_condition && (
        <Detail label="Success condition">{spec.success_condition}</Detail>
      )}
    </>
  );
}

function Scenario({ spec }: { spec: ConversationSpec }) {
  return (
    <details className="text-sm">
      <summary className="cursor-pointer text-muted-foreground">
        What the simulated user was told
      </summary>
      <dl className="mt-2 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-2">
        <ScenarioDetails spec={spec} />
      </dl>
    </details>
  );
}

export function FixedHistory({
  messages,
}: {
  messages: NonNullable<ConversationSpec["history"]>;
}) {
  if (messages.length === 0) return null;
  return (
    <details className="mb-3 text-sm">
      <summary className="cursor-pointer text-muted-foreground">
        Earlier messages, fixed by the case ({messages.length})
      </summary>
      <Card className="mt-2">
        <CardContent className="flex flex-col gap-4">
          {messages.map((message, index) => (
            <Message
              key={index}
              role={message.role === "user" ? "user" : "agent"}
              text={message.content}
            />
          ))}
        </CardContent>
      </Card>
    </details>
  );
}

function StopOnStuck({ spec }: { spec?: ConversationSpec | null }) {
  if (!spec?.stop_on_stuck) return null;
  return (
    <p className="text-sm text-muted-foreground">
      The conversation ends early when the agent is stuck.
    </p>
  );
}

export function ExpectedReply({ text }: { text?: string }) {
  if (!text) return null;
  return (
    <p className="text-sm whitespace-pre-line text-muted-foreground">
      Expected of the reply: {text}
    </p>
  );
}

export function ConversationView({
  record,
  spec,
  trajectory,
  trajectoryError,
}: {
  record: ConversationRecord;
  spec?: ConversationSpec | null;
  trajectory: AtifTrajectory | null;
  trajectoryError: string | null;
}) {
  const { turns, authorsKnown, repliesPlaced } = conversationTurns(
    record,
    trajectory,
    spec,
  );
  const notReached = Object.entries(spec?.expect ?? {}).filter(
    ([number]) => Number(number) > turns.length,
  );
  return (
    <>
      <div className="eyebrow">Conversation</div>
      <div className="mb-3 flex flex-col gap-2">
        <p className="text-sm text-muted-foreground">
          {PLAYED_BY[record.mode]}. {record.turns} of at most {record.max_turns}{" "}
          {record.max_turns === 1 ? "turn" : "turns"}. Ended because{" "}
          {endedText(record.ended_by)}.
        </p>
        <StopOnStuck spec={spec} />
        {spec?.user.goal && <Scenario spec={spec} />}
        {record.truncated && (
          <p className="text-sm text-muted-foreground">
            Some long user messages were cut when they were saved.
          </p>
        )}
        {!trajectory && !trajectoryError && (
          <p className="text-sm text-muted-foreground">Loading the replies…</p>
        )}
        {trajectoryError && (
          <div className="pane-status error">
            The agent's replies could not be loaded: {trajectoryError}
          </div>
        )}
        {trajectory && !repliesPlaced && (
          <p className="text-sm text-muted-foreground">
            The trajectory does not say which reply belongs to which turn. The
            Trajectory tab shows all of it.
          </p>
        )}
      </div>
      <FixedHistory messages={spec?.history ?? []} />
      <ol className="flex flex-col gap-3">
        {turns.map((turn) => (
          <li key={turn.number} aria-label={`Turn ${turn.number}`}>
            <Card>
              <CardContent className="flex flex-col gap-4">
                <div className="flex flex-wrap items-baseline justify-between gap-x-3 text-meta">
                  <span className="font-medium">Turn {turn.number}</span>
                  {authorsKnown && (
                    <span className="text-muted-foreground">
                      {turn.byCase
                        ? "Message from the case"
                        : "Message by the simulated user"}
                    </span>
                  )}
                </div>
                <Message role="user" text={turn.user} />
                <ExpectedReply text={spec?.expect?.[turn.number]} />
                {turn.replies.map((reply, index) => (
                  <Message key={index} role="agent" text={reply} />
                ))}
                {repliesPlaced && turn.replies.length === 0 && (
                  <p className="text-sm text-muted-foreground">
                    The agent did not reply.
                  </p>
                )}
              </CardContent>
            </Card>
          </li>
        ))}
      </ol>
      {notReached.map(([number, text]) => (
        <p
          key={number}
          className="mt-3 text-sm whitespace-pre-line text-muted-foreground"
        >
          Turn {number} was not reached. Expected of its reply: {text}
        </p>
      ))}
      {record.reason && (
        <p className="mt-3 text-sm text-muted-foreground">
          Why it ended: {record.reason}
        </p>
      )}
    </>
  );
}
