import { useId, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { FormDialogFooter } from "../lib/FormDialogFooter";
import { apiJson } from "../lib/api";
import { ApiKeyField } from "../lib/ApiKeyField";
import type { ApiKeyValue } from "../lib/ApiKeyField";
import { API_TYPE_NOTE, API_TYPES, ENDPOINT_NOTE } from "../lib/endpoint";
import { FORM_DIALOG, FORM_DIALOG_BODY } from "../lib/formDialog";
import type { LlmProviderInfo } from "../lib/types";
import { Input } from "@/components/ui/input";
import { Field, FieldDescription, FieldLabel } from "@/components/ui/field";
import { Select } from "../lib/Select";
import {
  API_TYPE_HINTS,
  CUSTOM_PRESET,
  LLM_PRESETS,
  presetFor,
} from "../lib/llmPresets";

export function providerBody(
  name: string,
  baseUrl: string,
  apiType: string,
  apiKey: ApiKeyValue,
  current?: LlmProviderInfo,
): Record<string, unknown> {
  const body: Record<string, unknown> = current
    ? {}
    : { name: name.trim(), base_url: baseUrl.trim(), api_type: apiType };
  if (current && baseUrl.trim() !== current.base_url)
    body.base_url = baseUrl.trim();
  if (current && apiType !== current.api_type) body.api_type = apiType;
  if (apiKey.key) body.api_key = apiKey.key;
  else if (apiKey.clear) body.api_key = null;
  return body;
}

export function LlmProviderForm({
  provider,
  onSaved,
  onClose,
}: {
  provider?: LlmProviderInfo;
  onSaved: () => void;
  onClose: () => void;
}) {
  const formId = useId();
  const [name, setName] = useState(provider?.name ?? "");
  const [baseUrl, setBaseUrl] = useState(provider?.base_url ?? "");
  const [preset, setPreset] = useState(
    provider
      ? (presetFor(provider.base_url ?? "")?.value ?? CUSTOM_PRESET)
      : "",
  );
  const [apiType, setApiType] = useState(provider?.api_type ?? "openai");
  const pickPreset = (value: string) => {
    setPreset(value);
    const found = LLM_PRESETS.find((p) => p.value === value);
    if (found) {
      setBaseUrl(found.baseUrl);
      setApiType(found.apiType);
    }
  };
  const [apiKey, setApiKey] = useState<ApiKeyValue>({ key: "", clear: false });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const urlClearsKey =
    !!provider?.has_api_key &&
    baseUrl.trim() !== provider.base_url &&
    !apiKey.key;
  const missing = !baseUrl.trim() || (!provider && !name.trim());

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const body = providerBody(name, baseUrl, apiType, apiKey, provider);
      await (provider
        ? apiJson(
            `/llm-providers/${encodeURIComponent(provider.name)}`,
            "PATCH",
            body,
          )
        : apiJson("/llm-providers", "POST", body));
      onSaved();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className={FORM_DIALOG}>
        <DialogHeader>
          <DialogTitle>
            {provider ? "Edit LLM provider" : "New LLM provider"}
          </DialogTitle>
          {provider && (
            <DialogDescription className="font-mono">
              {provider.name}
            </DialogDescription>
          )}
        </DialogHeader>
        <div className={FORM_DIALOG_BODY}>
          {!provider && (
            <Field>
              <FieldLabel htmlFor={`${formId}-name`}>Name</FieldLabel>
              <Input
                id={`${formId}-name`}
                placeholder="openai"
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            </Field>
          )}
          <Field>
            <FieldLabel htmlFor={`${formId}-preset`}>Preset</FieldLabel>
            <Select
              id={`${formId}-preset`}
              ariaLabel="provider preset"
              value={preset}
              onChange={pickPreset}
              placeholder="Pick a preset"
              options={[
                ...LLM_PRESETS.map((p) => ({ value: p.value, label: p.label })),
                { value: CUSTOM_PRESET, label: "Custom URL" },
              ]}
            />
          </Field>
          <Field>
            <FieldLabel htmlFor={`${formId}-base-url`}>Base URL</FieldLabel>
            <Input
              id={`${formId}-base-url`}
              placeholder="https://api.openai.com/v1"
              value={baseUrl}
              onChange={(e) => {
                setBaseUrl(e.target.value);
                setPreset(presetFor(e.target.value)?.value ?? CUSTOM_PRESET);
              }}
            />
            <FieldDescription>{ENDPOINT_NOTE}</FieldDescription>
          </Field>
          <Field>
            <FieldLabel htmlFor={`${formId}-api-type`}>API type</FieldLabel>
            <Select
              id={`${formId}-api-type`}
              ariaLabel="API type"
              value={apiType}
              onChange={setApiType}
              searchable
              options={API_TYPES.map((t) => ({ value: t, label: t }))}
            />
            <FieldDescription>
              {API_TYPE_NOTE} {API_TYPE_HINTS[apiType] ?? ""}
            </FieldDescription>
          </Field>
          <Field>
            <FieldLabel htmlFor={`${formId}-api-key`}>API key</FieldLabel>
            <ApiKeyField
              id={`${formId}-api-key`}
              hasKey={provider?.has_api_key ?? false}
              value={apiKey}
              onChange={setApiKey}
            />
          </Field>
          {urlClearsKey && (
            <p className="text-xs text-err-text">
              Saving a new base URL removes the stored API key. Enter the key
              for the new URL above.
            </p>
          )}
        </div>
        <FormDialogFooter errors={[error]}>
          <DialogClose render={<Button variant="outline" />}>
            Cancel
          </DialogClose>
          <Button disabled={busy || missing} onClick={save}>
            {provider ? "Save" : "Create provider"}
          </Button>
        </FormDialogFooter>
      </DialogContent>
    </Dialog>
  );
}
