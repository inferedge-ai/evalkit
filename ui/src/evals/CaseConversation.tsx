import { Fragment } from "react";
import { Link } from "react-router-dom";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { PLAYED_BY } from "../lib/conversation";
import { questionText } from "../lib/format";
import { useApi } from "../lib/query";
import type {
  CaseScoresResponse,
  CaseView,
  ConversationSpec,
  RunDetail,
} from "../lib/types";
import {
  ConversationView,
  ExpectedReply,
  Message,
  Scenario,
  StopOnStuck,
} from "./ConversationView";

function PlannedConversation({
  example,
  spec,
}: {
  example: CaseView;
  spec: ConversationSpec;
}) {
  const { mode, turns = [] } = spec.user;
  const simulated = mode === "simulated" || mode === "hybrid";
  return (
    <>
      <div className="eyebrow">Conversation</div>
      <div className="mb-3 flex flex-col gap-2">
        <p className="text-sm text-muted-foreground">
          {PLAYED_BY[mode]}. These are the messages written in the case.
        </p>
        <StopOnStuck spec={spec} />
        {spec.user.goal && <Scenario spec={spec} />}
      </div>
      <Card>
        <CardContent className="flex flex-col gap-4">
          {(spec.history ?? []).map((message, index) => (
            <Message
              key={`history-${index}`}
              role={message.role === "user" ? "user" : "agent"}
              text={message.content}
            />
          ))}
          {[questionText(example.input), ...turns].map((text, index) => (
            <Fragment key={`user-${index}`}>
              <Message role="user" text={text} />
              <ExpectedReply text={spec.expect?.[index + 1]} />
            </Fragment>
          ))}
          {simulated && (
            <p className="text-sm text-muted-foreground">
              After {turns.length > 0 ? "these" : "this"}, the simulated user
              writes each message during the run
              {spec.max_turns ? `, up to ${spec.max_turns} turns in all` : ""}.
            </p>
          )}
        </CardContent>
      </Card>
    </>
  );
}

export function CaseConversation({
  scoresPath,
  example,
  spec,
}: {
  scoresPath: string;
  example: CaseView;
  spec: ConversationSpec;
}) {
  const scores = useApi<CaseScoresResponse>(scoresPath);
  const latest = scores.data?.points[0] ?? null;
  const experiment = latest ? `/experiments/${latest.experiment_id}` : null;
  const onlyThisCase = `?case_id=${encodeURIComponent(example.case_id)}`;
  const runs = useApi<RunDetail[]>(
    experiment && `${experiment}/runs${onlyThisCase}`,
  );
  const pinnedCases = useApi<CaseView[]>(
    experiment && `${experiment}/cases${onlyThisCase}`,
  );

  const planned = <PlannedConversation example={example} spec={spec} />;
  const error = scores.error ?? runs.error ?? pinnedCases.error;
  if (error)
    return (
      <>
        {planned}
        <div className="pane-status error mt-3">
          The latest run could not be loaded: {String(error)}
        </div>
      </>
    );
  if (!scores.data || (latest && (!runs.data || !pinnedCases.data)))
    return (
      <>
        <div className="eyebrow">Conversation</div>
        <Skeleton className="h-48 w-full rounded-xl" />
      </>
    );
  if (!latest)
    return (
      <>
        {planned}
        <p className="mt-3 text-sm text-muted-foreground">
          This case has not run yet. After a run, the whole conversation shows
          here.
        </p>
      </>
    );

  const run = runs.data?.find((r) => r.agent_run.metrics.conversation);
  const record = run?.agent_run.metrics.conversation;
  const link = (
    <Link
      className="text-brand hover:underline"
      to={`${experiment}/${encodeURIComponent(example.case_id)}`}
    >
      experiment #{latest.number}
    </Link>
  );
  if (!run || !record)
    return (
      <>
        {planned}
        <p className="mt-3 text-sm text-muted-foreground">
          The latest run, in {link}, saved no conversation.
        </p>
      </>
    );

  const pinned = pinnedCases.data?.[0];
  const current = pinned?.content_hash === example.content_hash;
  const repetition =
    latest.repetitions > 1 ? `, repetition ${run.repetition}` : "";
  return (
    <>
      {!current && planned}
      <ConversationView
        key={run.experiment_run_id}
        record={record}
        spec={pinned?.conversation}
        heading={current ? "Conversation" : "Latest run"}
        source={
          <>
            From the latest run, in {link}
            {repetition}.{!current && " The case has changed since that run."}
          </>
        }
      />
    </>
  );
}
