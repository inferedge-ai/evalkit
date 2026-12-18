import { useId, useState } from "react";
import { KeyRound } from "lucide-react";
import { apiJson } from "../lib/api";
import { fmtWhen } from "../lib/format";
import { FormDialogFooter } from "../lib/FormDialogFooter";
import { FORM_DIALOG, FORM_DIALOG_BODY } from "../lib/formDialog";
import { getReadOnlyReason } from "../lib/access";
import { refreshQueries, useApi } from "../lib/query";
import type {
  CreatedTracingToken,
  TracingTokenInfo,
  WorkspaceInfo,
} from "../lib/types";
import { CopyButton } from "../lib/ui";
import { useMe } from "../shell/capabilities";
import { Empty } from "@/components/widgets/Empty";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Field, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";

const TOKEN_COLUMNS =
  "grid-cols-[minmax(0,1fr)_auto_auto_auto_auto] items-center";

export function buildEnvLines(origin: string, token: string): string[] {
  return [
    `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=${origin}/api/otel/v1/traces`,
    `OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20${token}'`,
  ];
}

export function buildSdkSnippet(): string {
  return [
    "from evalkit.sdk import tracing",
    "",
    "tracing.register()",
    "",
    'with tracing.agent("<agent>"):',
    "    ...",
  ].join("\n");
}

function CodeBlock({ text, label }: { text: string; label: string }) {
  return (
    <div className="flex items-start gap-2 rounded-lg border bg-muted/40 p-2">
      <pre
        aria-label={label}
        className="min-w-0 flex-1 font-mono text-xs leading-5 break-all whitespace-pre-wrap"
      >
        {text}
      </pre>
      <CopyButton text={text} />
    </div>
  );
}

function HowToUse({
  ws,
  created,
}: {
  ws: string;
  created: CreatedTracingToken;
}) {
  const env = buildEnvLines(window.location.origin, created.token).join("\n");
  return (
    <div className="flex flex-col gap-3 text-sm">
      <p
        role="status"
        className="rounded-lg bg-ok-bg px-3 py-2 text-xs text-ok"
      >
        Copy the token now. It is shown only once.
      </p>
      <CodeBlock label="token" text={created.token} />
      <h3 className="mt-1 font-medium">How to use it</h3>
      <p className="text-xs text-muted-foreground">
        Set these in the deployment's environment. Any OpenTelemetry SDK reads
        them.
      </p>
      <CodeBlock label="environment" text={env} />
      <p className="text-xs text-muted-foreground">
        Name the agent on every span with the{" "}
        <span className="font-mono">evalkit.agent</span> span or resource
        attribute. A bare name is an agent in @{ws}. With the evalkit SDK, one
        process can run several agents:
      </p>
      <CodeBlock label="evalkit SDK" text={buildSdkSnippet()} />
    </div>
  );
}

function NewTokenDialog({
  ws,
  onClose,
}: {
  ws: WorkspaceInfo;
  onClose: () => void;
}) {
  const formId = useId();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<CreatedTracingToken | null>(null);

  const create = async () => {
    setBusy(true);
    setError(null);
    try {
      const body = await apiJson<CreatedTracingToken>(
        `/workspaces/${encodeURIComponent(ws.name)}/tracing-tokens`,
        "POST",
        { name: name.trim(), description: description.trim() || null },
      );
      setCreated(body);
      void refreshQueries();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        className={created ? `${FORM_DIALOG} sm:max-w-180` : FORM_DIALOG}
      >
        <DialogHeader>
          <DialogTitle>
            {created ? "Tracing token created" : "New tracing token"}
          </DialogTitle>
          <DialogDescription className="font-mono">
            {created ? `${created.name} · @${ws.name}` : `@${ws.name}`}
          </DialogDescription>
        </DialogHeader>
        <div className={FORM_DIALOG_BODY}>
          {created ? (
            <HowToUse ws={ws.name} created={created} />
          ) : (
            <>
              <p className="text-xs text-muted-foreground">
                Any agent in @{ws.name} can send traces with this token. Make
                one per deployment, so you can revoke it on its own.
              </p>
              <Field>
                <FieldLabel htmlFor={`${formId}-name`}>Name</FieldLabel>
                <Input
                  id={`${formId}-name`}
                  aria-label="name"
                  placeholder="finagent prod"
                  maxLength={100}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
              </Field>
              <Field>
                <FieldLabel htmlFor={`${formId}-description`}>
                  Description (optional)
                </FieldLabel>
                <Textarea
                  id={`${formId}-description`}
                  aria-label="description"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                />
              </Field>
            </>
          )}
        </div>
        <FormDialogFooter errors={[error]}>
          {created ? (
            <DialogClose render={<Button />}>Close</DialogClose>
          ) : (
            <>
              <DialogClose render={<Button variant="outline" />}>
                Cancel
              </DialogClose>
              <Button disabled={busy || !name.trim()} onClick={create}>
                Create token
              </Button>
            </>
          )}
        </FormDialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function TokenRow({
  row,
  canEdit,
  onRevoke,
}: {
  row: TracingTokenInfo;
  canEdit: boolean;
  onRevoke: (row: TracingTokenInfo) => void;
}) {
  return (
    <div className={`row ${TOKEN_COLUMNS}`}>
      <span className="flex min-w-0 flex-col">
        <span className="row-strong truncate">{row.name}</span>
        {row.description && (
          <span className="row-meta truncate">{row.description}</span>
        )}
      </span>
      <span className="font-mono text-xs">{row.prefix}…</span>
      <span className="row-meta whitespace-nowrap">
        by {row.created_by} {fmtWhen(row.created_at) ?? ""}
      </span>
      <span className="row-meta whitespace-nowrap">
        last used {fmtWhen(row.last_used_at) ?? "never"}
      </span>
      {canEdit ? (
        <Button variant="outline" size="sm" onClick={() => onRevoke(row)}>
          revoke
        </Button>
      ) : (
        <span />
      )}
    </div>
  );
}

function RevokeDialog({
  row,
  onClose,
  onRevoke,
}: {
  row: TracingTokenInfo | null;
  onClose: () => void;
  onRevoke: (row: TracingTokenInfo) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const revoke = async () => {
    if (!row || busy) return;
    setBusy(true);
    await onRevoke(row);
    setBusy(false);
    onClose();
  };
  return (
    <AlertDialog
      open={row !== null}
      onOpenChange={(open) => !open && onClose()}
    >
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Revoke {row?.name}?</AlertDialogTitle>
          <AlertDialogDescription>
            Deployments that use{" "}
            <span className="font-mono">{row?.prefix}…</span> keep sending
            spans, but the collector answers 401 and stores none of them.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction
            variant="destructive"
            disabled={busy}
            onClick={() => void revoke()}
          >
            Revoke
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

export function TracingTokensTab({ ws }: { ws: WorkspaceInfo }) {
  const me = useMe();
  const base = `/workspaces/${encodeURIComponent(ws.name)}/tracing-tokens`;
  const listed = useApi<TracingTokenInfo[]>(base);
  const rows = listed.data;
  const [creating, setCreating] = useState(false);
  const [revoking, setRevoking] = useState<TracingTokenInfo | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const error = actionError ?? listed.error?.message ?? null;
  const readOnlyReason = getReadOnlyReason(me, ws);
  const canEdit = readOnlyReason === null;

  const revoke = async (row: TracingTokenInfo) => {
    setActionError(null);
    try {
      await apiJson(`${base}/${row.id}`, "DELETE");
      void refreshQueries();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <>
      <div className="mb-3 flex flex-wrap items-start justify-between gap-2">
        <p className="max-w-3xl text-xs text-muted-foreground">
          Deployed agents send traces to evalkit with a tracing token. Any agent
          in @{ws.name} can use it; each span names its agent. A token reaches
          only the trace collector and works until a writer revokes it.
        </p>
        {canEdit && (
          <Button variant="outline" size="sm" onClick={() => setCreating(true)}>
            New token
          </Button>
        )}
      </div>
      {error && <div className="pane-status error">{error}</div>}
      {rows === undefined && !listed.error && (
        <Card className="rows gap-0 py-0">
          {Array.from({ length: 2 }, (_, i) => (
            <div key={i} className={`row ${TOKEN_COLUMNS}`}>
              <Skeleton className="h-4 w-32" />
              <Skeleton className="h-4 w-24" />
              <Skeleton className="h-3 w-32" />
              <Skeleton className="h-3 w-24" />
            </div>
          ))}
        </Card>
      )}
      {rows?.length === 0 && (
        <Card className="py-8">
          <Empty
            icon={KeyRound}
            title={`No tracing tokens in @${ws.name}`}
            description={
              readOnlyReason ?? (
                <>
                  Make one with New token, or run{" "}
                  <span className="font-mono">
                    evalkit tokens create --workspace {ws.name} --name
                    &lt;name&gt;
                  </span>
                  .
                </>
              )
            }
          />
        </Card>
      )}
      {!!rows?.length && (
        <Card className="rows gap-0 py-0">
          {rows.map((row) => (
            <TokenRow
              key={row.id}
              row={row}
              canEdit={canEdit}
              onRevoke={setRevoking}
            />
          ))}
        </Card>
      )}
      <RevokeDialog
        row={revoking}
        onClose={() => setRevoking(null)}
        onRevoke={revoke}
      />
      {creating && (
        <NewTokenDialog ws={ws} onClose={() => setCreating(false)} />
      )}
    </>
  );
}
