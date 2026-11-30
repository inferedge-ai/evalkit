import { describe, expect, it } from "vitest";
import { providerBody } from "./LlmProviderForm";
import type { LlmProviderInfo } from "../lib/types";

const current: LlmProviderInfo = {
  name: "openai",
  base_url: "https://api.openai.com/v1",
  api_type: "openai",
  has_api_key: true,
  archived: false,
};
const none = { key: "", clear: false };

describe("LLM provider form body", () => {
  it("creates with name, base URL, API type and an optional key", () => {
    expect(
      providerBody(" proxy ", " https://o/v1 ", "litellm_proxy", none),
    ).toEqual({
      name: "proxy",
      base_url: "https://o/v1",
      api_type: "litellm_proxy",
    });
    expect(
      providerBody("o", "https://o/v1", "openai", { key: "sk", clear: false })
        .api_key,
    ).toBe("sk");
  });

  it("edits only what changed", () => {
    expect(providerBody("", current.base_url, "openai", none, current)).toEqual(
      {},
    );
    expect(
      providerBody("", "https://moved/v1", "openai", none, current),
    ).toEqual({ base_url: "https://moved/v1" });
    expect(
      providerBody("", current.base_url, "litellm_proxy", none, current),
    ).toEqual({ api_type: "litellm_proxy" });
    expect(
      providerBody(
        "",
        current.base_url,
        "openai",
        { key: "", clear: true },
        current,
      ),
    ).toEqual({ api_key: null });
  });
});
