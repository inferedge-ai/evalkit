export interface LlmPreset {
  value: string;
  label: string;
  baseUrl: string;
  apiType: string;
}

export const LLM_PRESETS: LlmPreset[] = [
  {
    value: "openai",
    label: "OpenAI",
    baseUrl: "https://api.openai.com/v1",
    apiType: "openai",
  },
  {
    value: "anthropic",
    label: "Anthropic",
    baseUrl: "https://api.anthropic.com",
    apiType: "anthropic",
  },
  {
    value: "gemini",
    label: "Gemini",
    baseUrl: "https://generativelanguage.googleapis.com/v1beta",
    apiType: "gemini",
  },
  {
    value: "openrouter",
    label: "OpenRouter",
    baseUrl: "https://openrouter.ai/api/v1",
    apiType: "openrouter",
  },
  {
    value: "vercel",
    label: "Vercel AI Gateway",
    baseUrl: "https://ai-gateway.vercel.sh/v1",
    apiType: "vercel_ai_gateway",
  },
];

export const CUSTOM_PRESET = "custom";

export function presetFor(baseUrl: string): LlmPreset | undefined {
  const url = baseUrl.trim().replace(/\/+$/, "");
  return LLM_PRESETS.find((p) => p.baseUrl === url);
}

export const API_TYPE_HINTS: Record<string, string> = {
  anthropic:
    "Anthropic's base URL has no /v1: https://api.anthropic.com. evalkit adds the path.",
  gemini:
    "Gemini's base URL ends at the API version: https://generativelanguage.googleapis.com/v1beta.",
};
