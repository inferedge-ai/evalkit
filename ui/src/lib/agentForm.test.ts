import { describe, expect, it } from "vitest";
import {
  agentFormErrors,
  agentFormFrom,
  createAgentBody,
  editAgentBody,
  emptyAgentForm,
  listsHarnessRuns,
  storesAppRuns,
  toLocalInput,
  urlClearsKey,
} from "./agentForm";
import type { AgentInfo } from "./types";

describe("agent form", () => {
  it("needs a name without @", () => {
    expect(agentFormErrors(emptyAgentForm("dev"), "create")).toContain(
      "Name is required.",
    );
    const bad = { ...emptyAgentForm("dev"), name: "a@b" };
    expect(agentFormErrors(bad, "create")).toContain("Name cannot contain @.");
  });

  it("requires a JSON span mapping when trajectories come from traces", () => {
    const otel = {
      ...emptyAgentForm("dev"),
      name: "traced",
      trajectory_source: "otel" as const,
    };
    expect(agentFormErrors(otel, "create")[0]).toMatch(/needs a span mapping/);
    expect(agentFormErrors({ ...otel, mapping: "[1]" }, "create")).toEqual([
      "The span mapping is not a JSON object.",
    ]);
    const ok = { ...otel, mapping: '{"schema_version": "1"}' };
    expect(agentFormErrors(ok, "create")).toEqual([]);
    expect(createAgentBody(ok).mapping).toEqual({ schema_version: "1" });
  });

  it("sends a trace source with its project and import timings", () => {
    const otel = {
      ...emptyAgentForm("dev"),
      name: "traced",
      trajectory_source: "otel" as const,
      mapping: '{"schema_version": "1"}',
      trace_source: "phx",
    };
    expect(agentFormErrors(otel, "create")).toEqual([
      "A trace source needs the agent's project in it.",
    ]);
    const ok = { ...otel, project: " ra " };
    expect(agentFormErrors(ok, "create")).toEqual([]);
    expect(createAgentBody(ok).settings).toMatchObject({
      trace_source: "phx",
      project: "ra",
      import_settle_seconds: 15,
      import_wait_seconds: 120,
      app_runs_cron: "*/5 * * * *",
      app_runs_per_pass: 100,
    });
    const atif = { ...ok, trajectory_source: "atif" as const, project: "" };
    expect(agentFormErrors(atif, "create")).toEqual([]);
    expect(createAgentBody(atif).settings).toMatchObject({
      trace_source: null,
      project: null,
    });
    const none = createAgentBody({ ...ok, trace_source: "" }).settings;
    expect(none).toMatchObject({ trace_source: null, project: null });
  });

  it("rejects settings that are not whole numbers", () => {
    const values = { ...emptyAgentForm("dev"), name: "a" };
    values.settings.max_concurrent_runs = "2.5";
    expect(agentFormErrors(values, "create")).toEqual([
      "Max concurrent runs must be a whole number of at least 1.",
    ]);
  });

  it("rejects empty settings and zero concurrent runs", () => {
    const values = { ...emptyAgentForm("dev"), name: "a" };
    values.settings.max_concurrent_runs = "0";
    values.settings.run_timeout_seconds = " ";
    expect(agentFormErrors(values, "create")).toEqual([
      "Max concurrent runs must be a whole number of at least 1.",
      "Run timeout (s) must be a whole number of at least 0.",
    ]);
  });

  it("builds create and edit bodies", () => {
    const values = {
      ...emptyAgentForm("dev"),
      name: " ouragent ",
      harness_url: "http://h",
    };
    expect(createAgentBody(values)).toMatchObject({
      workspace: "dev",
      name: "ouragent",
      harness_url: "http://h",
      mapping: null,
      settings: { max_concurrent_runs: 4 },
    });
    const current = {
      settings: { provides: { thinking: true }, max_concurrent_runs: 4 },
    } as unknown as AgentInfo;
    expect(
      editAgentBody({ ...values, harness_url: "" }, current),
    ).toMatchObject({
      harness_url: null,
      settings: { provides: { thinking: true }, max_concurrent_runs: 4 },
    });
  });

  it("keeps, checks and sends the conversation timeout", () => {
    expect(createAgentBody(emptyAgentForm("dev")).settings).toMatchObject({
      conversation_timeout_seconds: 3600,
    });
    const agent = {
      trajectory_source: "atif",
      settings: { conversation_timeout_seconds: 900 },
    } as unknown as AgentInfo;
    const values = agentFormFrom(agent);
    expect(values.settings.conversation_timeout_seconds).toBe("900");
    values.settings.conversation_timeout_seconds = "0";
    expect(agentFormErrors(values, "edit")).toEqual([
      "Conversation timeout (s) must be a whole number of at least 1.",
    ]);
    values.settings.conversation_timeout_seconds = "1200";
    expect(editAgentBody(values, agent)).toMatchObject({
      settings: { conversation_timeout_seconds: 1200 },
    });
  });

  it("sends a trajectory source switch only when it changes", () => {
    const atif = {
      trajectory_source: "atif",
      settings: { max_concurrent_runs: 4 },
    } as unknown as AgentInfo;
    const values = agentFormFrom(atif);
    expect(editAgentBody(values, atif)).not.toHaveProperty("trajectory_source");
    const otel = { ...values, trajectory_source: "otel" as const };
    expect(editAgentBody(otel, atif)).toMatchObject({
      trajectory_source: "otel",
    });
    expect(editAgentBody(otel, atif)).not.toHaveProperty("mapping");
    expect(
      editAgentBody({ ...otel, mapping: '{"session_id": {}}' }, atif),
    ).toMatchObject({ trajectory_source: "otel", mapping: { session_id: {} } });
    expect(agentFormErrors({ ...otel, mapping: "[1]" }, "edit")).toContain(
      "The span mapping is not a JSON object.",
    );
  });

  it("sends a key only when one is typed or cleared", () => {
    const values = { ...emptyAgentForm("dev"), name: "a" };
    expect(createAgentBody(values)).not.toHaveProperty("api_key");
    const typed = { ...values, api_key: { key: "sk", clear: false } };
    expect(createAgentBody(typed).api_key).toBe("sk");
    const current = {
      harness_url: "http://h",
      has_api_key: true,
      settings: { max_concurrent_runs: 4 },
    } as unknown as AgentInfo;
    const kept = { ...values, harness_url: "http://h" };
    expect(editAgentBody(kept, current)).not.toHaveProperty("api_key");
    const cleared = { ...kept, api_key: { key: "", clear: true } };
    expect(editAgentBody(cleared, current).api_key).toBeNull();
    expect(urlClearsKey(kept, current)).toBe(false);
    expect(urlClearsKey({ ...kept, harness_url: "http://new" }, current)).toBe(
      true,
    );
    expect(
      urlClearsKey(
        {
          ...kept,
          harness_url: "http://new",
          api_key: { key: "k", clear: true },
        },
        current,
      ),
    ).toBe(false);
  });
});

describe("app run settings", () => {
  const stored = {
    harness_url: "http://h",
    trajectory_source: "atif",
    has_api_key: true,
    app_runs_stored_until: "2026-11-20T10:00:00Z",
    settings: {
      max_concurrent_runs: 4,
      app_runs_cron: "*/10 * * * *",
      app_runs_per_pass: 25,
    },
  } as unknown as AgentInfo;

  it("creates an agent with its schedule, limit and start time", () => {
    const values = {
      ...emptyAgentForm("dev"),
      name: "a",
      harness_url: "http://h",
      app_runs_cron: " 0 * * * * ",
      app_runs_since: "2026-11-20T10:00",
    };
    values.settings.app_runs_per_pass = "20";
    const body = createAgentBody(values);
    expect(body.settings).toMatchObject({
      app_runs_cron: "0 * * * *",
      app_runs_per_pass: 20,
    });
    expect(body.app_runs_since).toBe(
      new Date("2026-11-20T10:00").toISOString(),
    );
  });

  it("sends a start time on edit only when the person changed it", () => {
    const values = agentFormFrom(stored);
    expect(values.app_runs_cron).toBe("*/10 * * * *");
    expect(values.settings.app_runs_per_pass).toBe("25");
    expect(editAgentBody(values, stored)).not.toHaveProperty("app_runs_since");
    const earlier = { ...values, app_runs_since: "2026-11-19T10:00" };
    expect(editAgentBody(earlier, stored).app_runs_since).toBe(
      new Date("2026-11-19T10:00").toISOString(),
    );
  });

  it("checks the schedule and the limit only for agents whose app runs are stored", () => {
    const personal = { ...agentFormFrom(stored), app_runs_cron: "hourly" };
    expect(storesAppRuns(personal, false)).toBe(false);
    expect(agentFormErrors(personal, "edit", false)).toEqual([]);
    expect(agentFormErrors(personal, "edit", true)).toEqual([
      "The app runs schedule is a cron expression of five fields, such as */5 * * * *.",
    ]);
    const traced = { ...personal, trajectory_source: "otel" as const };
    expect(storesAppRuns(traced, false)).toBe(true);
    expect(listsHarnessRuns(traced, true)).toBe(false);
    const bad = agentFormFrom(stored);
    bad.settings.app_runs_per_pass = "0";
    expect(agentFormErrors(bad, "edit", true)).toEqual([
      "Runs per pass must be a whole number of at least 1.",
    ]);
    bad.settings.app_runs_per_pass = "1001";
    expect(agentFormErrors(bad, "edit", true)).toEqual([
      "Runs per pass must be at most 1000.",
    ]);
    const late = {
      ...agentFormFrom(stored),
      app_runs_since: toLocalInput(new Date(Date.now() + 86400000)),
    };
    expect(agentFormErrors(late, "edit", true)).toEqual([
      "Store app runs since is in the future.",
    ]);
  });
});
