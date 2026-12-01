import { describe, expect, it } from "vitest";
import { judgeChoice, judgeOverride, paramRows, paramsOf } from "./judge";
import type { JudgeSettings } from "./types";

const defaults: JudgeSettings = {
  provider: "openai",
  model: "judge-model",
  reasoning_effort: "high",
  max_tokens: 32768,
};

describe("judge override", () => {
  it("prefills from the server default and sends nothing when unchanged", () => {
    expect(judgeChoice(defaults)).toEqual({
      model: "judge-model",
      provider: "openai",
      reasoning_effort: "high",
    });
    expect(judgeOverride(defaults, judgeChoice(defaults))).toBeNull();
  });

  it("without a server default, sends a judge once provider and model are picked", () => {
    const empty = { model: "", provider: "", reasoning_effort: "" };
    expect(judgeOverride(null, empty)).toBeNull();
    expect(judgeOverride(null, { ...empty, provider: "openai" })).toBeNull();
    expect(judgeOverride(null, judgeChoice(defaults))).toEqual({
      provider: "openai",
      model: "judge-model",
      reasoning_effort: "high",
    });
    expect(
      judgeOverride(null, { ...empty, provider: "openai", model: "m" }),
    ).toEqual({ provider: "openai", model: "m" });
  });

  it("leaves effort unset when neither the default nor the choice sets it", () => {
    const bare: JudgeSettings = { provider: "openai", model: "m" };
    expect(judgeChoice(bare).reasoning_effort).toBe("");
    expect(judgeOverride(bare, judgeChoice(bare))).toBeNull();
    expect(judgeOverride(bare, { ...judgeChoice(bare), model: "n" })).toEqual({
      provider: "openai",
      model: "n",
      reasoning_effort: null,
      base_url: null,
    });
  });

  it("sends the full settings when a field changes", () => {
    const changed = {
      ...judgeChoice(defaults),
      model: "other",
      reasoning_effort: " ",
    };
    expect(judgeOverride(defaults, changed)).toEqual({
      ...defaults,
      model: "other",
      base_url: null,
    });
  });
});

describe("judge params", () => {
  it("reads values as JSON when they parse, otherwise as text", () => {
    expect(
      paramsOf([
        { key: "temperature", value: "0" },
        { key: "seed", value: "7" },
        { key: "service_tier", value: "flex" },
        { key: " ", value: "dropped" },
      ]),
    ).toEqual({ temperature: 0, seed: 7, service_tier: "flex" });
  });

  it("shows stored values in the form they are typed", () => {
    expect(paramRows({ temperature: 0, service_tier: "flex" })).toEqual([
      { key: "temperature", value: "0" },
      { key: "service_tier", value: "flex" },
    ]);
  });
});
